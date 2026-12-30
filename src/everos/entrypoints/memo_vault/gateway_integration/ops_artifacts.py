"""Gateway 接入适配层原始资料（Artifact）版本与 Data DID 关联操作实现。"""

from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints, ValidationError

from ..storage import VaultStore
from .canonical import canonical_sha256, sha256_hex, utc_now_rfc3339
from .schemas import (
    CursorStr,
    DidStr,
    EthAddressStr,
    GatewayContractError,
    Hash32Str,
    IdStr,
    Sha256Str,
    StrictModel,
    UintStr,
    UuidStr,
)

TimestampStr = Annotated[
    str,
    StringConstraints(
        pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
    ),
]

ArtifactKindLiteral = Literal[
    "web_page", "conversation", "document", "pack", "agent_output"
]
RegistrationStatusLiteral = Literal["unregistered", "pending", "registered", "failed"]

ARTIFACT_KINDS = frozenset(
    {"web_page", "conversation", "document", "pack", "agent_output"}
)

_ARTIFACT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS vault_artifact_versions (
    artifact_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    source_kind TEXT NOT NULL DEFAULT '',
    source_ref_id TEXT NOT NULL DEFAULT '',
    source_uri TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    media_type TEXT NOT NULL,
    byte_length TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    blob_relpath TEXT NOT NULL DEFAULT '',
    data_did TEXT,
    data_did_version INTEGER,
    chain_id INTEGER,
    registration_status TEXT NOT NULL DEFAULT 'unregistered',
    registration_proof_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(artifact_id, version_id)
)
"""

_ARTIFACT_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS ix_vault_artifact_versions_space
    ON vault_artifact_versions(space_id, project_id, artifact_id)
"""


class ArtifactListInput(StrictModel):
    """artifact.list 查询筛选输入（严格拒绝未声明字段）。"""

    kind: ArtifactKindLiteral | None = None
    registration_status: RegistrationStatusLiteral | None = None
    cursor: CursorStr | None = None
    limit: Annotated[int, Field(ge=1, le=100)] | None = None


class DataDidLinkInput(StrictModel):
    """artifact.link_data_did 关联回写凭证输入（契约 5 节）。"""

    registration_request_id: UuidStr
    data_did: DidStr
    data_did_version: Annotated[int, Field(ge=1)]
    chain_id: int
    registry_address: EthAddressStr
    transaction_hash: Hash32Str
    finalized_block: UintStr
    content_sha256: Sha256Str
    digest: Hash32Str
    byte_length: UintStr
    verified_at: TimestampStr


class ArtifactVersionPathInput(StrictModel):
    """artifact 版本路径参数严格校验。"""

    artifact_id: IdStr
    version_id: IdStr


def ensure_artifact_schema(tenant_store: VaultStore) -> None:
    """在租户库中增量初始化原始资料版本表（幂等）。"""
    with tenant_store.connect() as db:
        db.execute(_ARTIFACT_TABLE_SQL)
        columns = {
            str(row["name"])
            for row in db.execute(
                "PRAGMA table_info(vault_artifact_versions)"
            ).fetchall()
        }
        if "source_uri" not in columns:
            db.execute(
                "ALTER TABLE vault_artifact_versions "
                "ADD COLUMN source_uri TEXT NOT NULL DEFAULT ''"
            )
        db.execute(_ARTIFACT_INDEX_SQL)


def _parse_model(model_cls: type[Any], raw_input: Any, request_id: str) -> Any:
    """使用 StrictModel 严格校验输入，失败时抛出统一契约异常。"""
    if not isinstance(raw_input, dict):
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message="Operation input must be a JSON object.",
            request_id=request_id,
        )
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


def _build_meter_events(
    *,
    request_id: str,
    attempt_id: str,
    operation_id: str,
    observed_at: str,
) -> list[dict[str, Any]]:
    """构建契约标准产品计量事件（operation_completed_count=1）。"""
    return [
        {
            "meter_event_id": (
                f"me_{request_id}_{operation_id.replace('.', '_')}"[:128]
            ),
            "attempt_id": attempt_id,
            "metric": "operation_completed_count",
            "unit": "call",
            "quantity": "1",
            "measurement": "actual",
            "source": "vault",
            "observed_at": observed_at,
        }
    ]


def _require_space_id(space: dict[str, Any], request_id: str) -> str:
    space_id = space.get("space_id") if isinstance(space, dict) else None
    if not isinstance(space_id, str) or not space_id:
        raise GatewayContractError(
            status_code=404,
            code="SPACE_NOT_FOUND",
            message="Memory space not found.",
            request_id=request_id,
        )
    return space_id


def _is_legacy_linked_space(space: dict[str, Any]) -> bool:
    """是否为关联历史 Vault 账号后指向原租户库的空间。"""
    return (
        str(space.get("platform") or "") == "memo_vault_legacy"
        or str(space.get("client_space_key") or "").startswith("legacy:")
    )


def _check_project_scope(
    *,
    space: dict[str, Any],
    project_id: str | None,
    allowed_project_ids: set[str] | None,
    request_id: str,
    error_code: str,
) -> None:
    """校验请求项目是否位于当前空间及授权项目范围内。"""
    if project_id is None:
        return
    if allowed_project_ids is not None and project_id not in allowed_project_ids:
        raise GatewayContractError(
            status_code=403,
            code=error_code,
            message="Project is outside the authorized scope.",
            request_id=request_id,
        )
    space_project_ids = space.get("project_ids")
    if (
        isinstance(space_project_ids, (list, tuple))
        and space_project_ids
        and project_id not in space_project_ids
    ):
        raise GatewayContractError(
            status_code=403,
            code=error_code,
            message="Project does not belong to this memory space.",
            request_id=request_id,
        )


def _row_to_artifact_version(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    """将数据库行转换为契约标准 ArtifactVersion 字典。"""
    data_did = row["data_did"]
    data_did_version = row["data_did_version"]
    return {
        "artifact_id": str(row["artifact_id"]),
        "version_id": str(row["version_id"]),
        "space_id": str(row["space_id"]),
        "project_id": str(row["project_id"]),
        "kind": str(row["kind"]),
        "name": str(row["name"]),
        "media_type": str(row["media_type"]),
        "byte_length": str(row["byte_length"]),
        "content_sha256": str(row["content_sha256"]),
        "created_at": str(row["created_at"]),
        "source_uri": str(row["source_uri"] or ""),
        "data_did": str(data_did) if data_did is not None else None,
        "data_did_version": int(data_did_version)
        if data_did_version is not None
        else None,
        "registration_status": str(row["registration_status"]),
    }


def _validate_blob_segment(value: str, field: str, request_id: str) -> str:
    """拒绝可导致路径穿越的标识符，保证原始字节落在租户目录内。"""
    if (
        not value
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or value in {".", ".."}
    ):
        raise GatewayContractError(
            status_code=422,
            code="INVALID_ARGUMENTS",
            message=f"{field} contains illegal path characters.",
            request_id=request_id,
        )
    return value


def _validate_record_fields(
    *,
    artifact_id: Any,
    version_id: Any,
    space_id: Any,
    project_id: Any,
    kind: Any,
    name: Any,
    media_type: Any,
    raw_bytes: Any,
    source_kind: Any,
    source_ref_id: Any,
    source_uri: Any,
    request_id: str,
) -> dict[str, Any]:
    """校验 record_artifact_version 的字段类型与长度约束。"""
    for field_name, value, max_len in (
        ("artifact_id", artifact_id, 128),
        ("version_id", version_id, 128),
        ("space_id", space_id, 128),
        ("project_id", project_id, 64),
        ("name", name, 240),
        ("media_type", media_type, 120),
    ):
        if not isinstance(value, str) or not (1 <= len(value) <= max_len):
            raise GatewayContractError(
                status_code=422,
                code="VALIDATION_FAILED",
                message=f"Field '{field_name}' must be a non-empty string.",
                request_id=request_id,
            )
    if kind not in ARTIFACT_KINDS:
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message="Field 'kind' is not a supported artifact kind.",
            request_id=request_id,
        )
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message="Field 'raw_bytes' must be bytes.",
            request_id=request_id,
        )
    if (
        not isinstance(source_kind, str)
        or not isinstance(source_ref_id, str)
        or not isinstance(source_uri, str)
    ):
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message=(
                "Fields 'source_kind', 'source_ref_id' and 'source_uri' "
                "must be strings."
            ),
            request_id=request_id,
        )
    if len(source_kind) > 64 or len(source_ref_id) > 256 or len(source_uri) > 2048:
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message="Source reference fields exceed length limits.",
            request_id=request_id,
        )
    return {
        "artifact_id": artifact_id,
        "version_id": version_id,
        "space_id": space_id,
        "project_id": project_id,
        "kind": kind,
        "name": name,
        "media_type": media_type,
        "raw_bytes": bytes(raw_bytes),
        "source_kind": source_kind,
        "source_ref_id": source_ref_id,
        "source_uri": source_uri,
    }


def record_artifact_version(
    tenant_store: VaultStore,
    *,
    artifact_id: str,
    version_id: str,
    space_id: str,
    project_id: str,
    kind: str,
    name: str,
    media_type: str,
    raw_bytes: bytes,
    source_kind: str = "",
    source_ref_id: str = "",
    source_uri: str = "",
) -> dict[str, Any]:
    """持久化不可变原始字节与版本元数据，返回标准 ArtifactVersion 字典。"""
    request_id = f"rec_{version_id}"
    fields = _validate_record_fields(
        artifact_id=artifact_id,
        version_id=version_id,
        space_id=space_id,
        project_id=project_id,
        kind=kind,
        name=name,
        media_type=media_type,
        raw_bytes=raw_bytes,
        source_kind=source_kind,
        source_ref_id=source_ref_id,
        source_uri=source_uri,
        request_id=request_id,
    )
    _validate_blob_segment(fields["artifact_id"], "artifact_id", request_id)
    _validate_blob_segment(fields["version_id"], "version_id", request_id)

    content_sha256 = sha256_hex(fields["raw_bytes"])
    byte_length = str(len(fields["raw_bytes"]))
    blob_relpath = (
        f"gateway_artifacts/{fields['artifact_id']}/{fields['version_id']}.bin"
    )
    blob_path = (
        Path(tenant_store.data_dir)
        / "gateway_artifacts"
        / fields["artifact_id"]
        / f"{fields['version_id']}.bin"
    )

    ensure_artifact_schema(tenant_store)

    with tenant_store.connect() as db:
        existing = db.execute(
            """SELECT * FROM vault_artifact_versions
               WHERE artifact_id = ? AND version_id = ?""",
            (fields["artifact_id"], fields["version_id"]),
        ).fetchone()
    if existing is not None:
        if (
            str(existing["content_sha256"]) != content_sha256
            or str(existing["byte_length"]) != byte_length
            or str(existing["space_id"]) != fields["space_id"]
            or str(existing["project_id"]) != fields["project_id"]
            or str(existing["kind"]) != fields["kind"]
        ):
            raise GatewayContractError(
                status_code=409,
                code="ARTIFACT_VERSION_CONFLICT",
                message="Artifact version already exists with different content.",
                request_id=request_id,
            )
        # 幂等复用：确保原字节文件存在但不覆盖已登记内容
        blob_path.parent.mkdir(parents=True, exist_ok=True)
        if not blob_path.exists():
            blob_path.write_bytes(fields["raw_bytes"])
        return _row_to_artifact_version(existing)

    blob_path.parent.mkdir(parents=True, exist_ok=True)
    blob_path.write_bytes(fields["raw_bytes"])

    now_iso = utc_now_rfc3339()
    try:
        with tenant_store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO vault_artifact_versions
                   (artifact_id, version_id, space_id, project_id, kind,
                    source_kind, source_ref_id, source_uri, name, media_type,
                    byte_length, content_sha256, blob_relpath, data_did,
                    data_did_version, chain_id, registration_status,
                    registration_proof_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL,
                           NULL, 'unregistered', NULL, ?, ?)""",
                (
                    fields["artifact_id"],
                    fields["version_id"],
                    fields["space_id"],
                    fields["project_id"],
                    fields["kind"],
                    fields["source_kind"],
                    fields["source_ref_id"],
                    fields["source_uri"],
                    fields["name"],
                    fields["media_type"],
                    byte_length,
                    content_sha256,
                    blob_relpath,
                    now_iso,
                    now_iso,
                ),
            )
            row = db.execute(
                """SELECT * FROM vault_artifact_versions
                   WHERE artifact_id = ? AND version_id = ?""",
                (fields["artifact_id"], fields["version_id"]),
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        # 并发写入同一版本：若内容一致则按幂等返回，否则冲突
        with tenant_store.connect() as db:
            raced = db.execute(
                """SELECT * FROM vault_artifact_versions
                   WHERE artifact_id = ? AND version_id = ?""",
                (fields["artifact_id"], fields["version_id"]),
            ).fetchone()
        if (
            raced is not None
            and str(raced["content_sha256"]) == content_sha256
            and str(raced["byte_length"]) == byte_length
        ):
            return _row_to_artifact_version(raced)
        raise GatewayContractError(
            status_code=409,
            code="ARTIFACT_VERSION_CONFLICT",
            message="Artifact version already exists with different content.",
            request_id=request_id,
        ) from exc

    assert row is not None
    return _row_to_artifact_version(row)


def _encode_cursor(offset: int, binding: str) -> str:
    """编码不透明分页游标并与查询绑定摘要绑定。"""
    raw = json.dumps({"o": offset, "b": binding}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str | None, binding: str, request_id: str) -> int:
    """解码分页游标；游标损坏或筛选条件变化时返回 409。"""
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


def _load_version_row(
    tenant_store: VaultStore,
    *,
    space: dict[str, Any],
    request_id: str,
    artifact_id: str,
    version_id: str,
    allowed_project_ids: set[str] | None = None,
) -> sqlite3.Row:
    """读取精确版本并校验空间、项目归属；越权或不存在抛出契约异常。"""
    path_input = _parse_model(
        ArtifactVersionPathInput,
        {"artifact_id": artifact_id, "version_id": version_id},
        request_id,
    )
    space_id = _require_space_id(space, request_id)
    ensure_artifact_schema(tenant_store)

    with tenant_store.connect() as db:
        rows = db.execute(
            """SELECT rowid AS _rowid, * FROM vault_artifact_versions
               WHERE artifact_id = ?
               ORDER BY created_at ASC, rowid ASC""",
            (path_input.artifact_id,),
        ).fetchall()
    if not rows:
        raise GatewayContractError(
            status_code=404,
            code="ARTIFACT_NOT_FOUND",
            message="Artifact not found.",
            request_id=request_id,
        )
    if (
        not _is_legacy_linked_space(space)
        and str(rows[0]["space_id"]) != space_id
    ):
        raise GatewayContractError(
            status_code=403,
            code="PERMISSION_DENIED",
            message="Artifact belongs to another memory space.",
            request_id=request_id,
        )
    target: sqlite3.Row | None = None
    for row in rows:
        if str(row["version_id"]) == path_input.version_id:
            target = row
            break
    if target is None:
        raise GatewayContractError(
            status_code=404,
            code="ARTIFACT_VERSION_NOT_FOUND",
            message="Artifact version not found.",
            request_id=request_id,
        )
    project_id = str(target["project_id"])
    if allowed_project_ids is not None and project_id not in allowed_project_ids:
        raise GatewayContractError(
            status_code=403,
            code="PERMISSION_DENIED",
            message="Artifact project is outside the authorized scope.",
            request_id=request_id,
        )
    space_project_ids = space.get("project_ids")
    if (
        isinstance(space_project_ids, (list, tuple))
        and space_project_ids
        and project_id not in space_project_ids
    ):
        raise GatewayContractError(
            status_code=403,
            code="PERMISSION_DENIED",
            message="Artifact project does not belong to this memory space.",
            request_id=request_id,
        )
    return target


def op_artifact_list(
    tenant_store: VaultStore,
    *,
    space: dict[str, Any],
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
    project_id: str | None = None,
    allowed_project_ids: set[str] | None = None,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """artifact.list：按空间与项目分页列出原始资料当前版本摘要。"""
    inp = _parse_model(ArtifactListInput, raw_input, request_id)
    space_id = _require_space_id(space, request_id)
    if project_id is not None and (
        not isinstance(project_id, str) or not (1 <= len(project_id) <= 64)
    ):
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message="Field 'project_id' must be a non-empty string.",
            request_id=request_id,
        )
    _check_project_scope(
        space=space,
        project_id=project_id,
        allowed_project_ids=allowed_project_ids,
        request_id=request_id,
        error_code="PROJECT_SCOPE_DENIED",
    )
    ensure_artifact_schema(tenant_store)

    legacy_linked = _is_legacy_linked_space(space)
    space_project_ids = [str(pid) for pid in (space.get("project_ids") or []) if pid]
    if legacy_linked and space_project_ids:
        placeholders = ",".join("?" for _ in space_project_ids)
        clauses = [f"project_id IN ({placeholders})"]
        params: list[Any] = list(space_project_ids)
    else:
        clauses = ["space_id = ?"]
        params = [space_id]
    rows: list[sqlite3.Row] = []
    skip_query = False
    if project_id is not None:
        clauses.append("project_id = ?")
        params.append(project_id)
    elif allowed_project_ids is not None:
        if not allowed_project_ids:
            skip_query = True
        else:
            placeholders = ",".join("?" for _ in sorted(allowed_project_ids))
            clauses.append(f"project_id IN ({placeholders})")
            params.extend(sorted(allowed_project_ids))
    if not skip_query:
        with tenant_store.connect() as db:
            rows = db.execute(
                "SELECT rowid AS _rowid, * FROM vault_artifact_versions WHERE "
                + " AND ".join(clauses)
                + " ORDER BY created_at ASC, rowid ASC",
                params,
            ).fetchall()

    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(str(row["artifact_id"]), []).append(row)

    summaries: list[dict[str, Any]] = []
    for artifact_id, versions in grouped.items():
        # 行已按 created_at、rowid 升序排列，最后一条即当前不可变版本
        current = versions[-1]
        if inp.kind is not None and str(current["kind"]) != inp.kind:
            continue
        if (
            inp.registration_status is not None
            and str(current["registration_status"]) != inp.registration_status
        ):
            continue
        summaries.append(
            {
                "artifact_id": artifact_id,
                "space_id": str(current["space_id"]),
                "project_id": str(current["project_id"]),
                "kind": str(current["kind"]),
                "current_version": _row_to_artifact_version(current),
                "version_count": len(versions),
            }
        )
    summaries.sort(
        key=lambda item: (
            item["current_version"]["created_at"],
            item["artifact_id"],
        ),
        reverse=True,
    )

    binding = canonical_sha256(
        {
            "op": "artifact.list",
            "space_id": space_id,
            "project_id": project_id,
            "kind": inp.kind,
            "registration_status": inp.registration_status,
            "allowed_project_ids": sorted(allowed_project_ids)
            if allowed_project_ids is not None
            else None,
        }
    )
    offset = _decode_cursor(inp.cursor, binding, request_id)
    limit = inp.limit or 20
    page_items = summaries[offset : offset + limit]
    next_cursor = (
        _encode_cursor(offset + limit, binding)
        if (offset + limit) < len(summaries)
        else None
    )
    now_iso = utc_now_rfc3339()
    meters = _build_meter_events(
        request_id=request_id,
        attempt_id=attempt_id,
        operation_id="artifact.list",
        observed_at=now_iso,
    )
    return 200, {"items": page_items, "next_cursor": next_cursor}, meters


def op_artifact_describe(
    tenant_store: VaultStore,
    *,
    space: dict[str, Any],
    request_id: str,
    attempt_id: str,
    artifact_id: str,
    version_id: str,
    allowed_project_ids: set[str] | None = None,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """artifact.describe：返回精确不可变版本的元数据与 Data DID 关联状态。"""
    row = _load_version_row(
        tenant_store,
        space=space,
        request_id=request_id,
        artifact_id=artifact_id,
        version_id=version_id,
        allowed_project_ids=allowed_project_ids,
    )
    now_iso = utc_now_rfc3339()
    meters = _build_meter_events(
        request_id=request_id,
        attempt_id=attempt_id,
        operation_id="artifact.describe",
        observed_at=now_iso,
    )
    return 200, _row_to_artifact_version(row), meters


def op_artifact_download(
    tenant_store: VaultStore,
    *,
    space: dict[str, Any],
    request_id: str,
    attempt_id: str,
    artifact_id: str,
    version_id: str,
    allowed_project_ids: set[str] | None = None,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """artifact.download：读取不可变原字节并重新校验 SHA-256 摘要。"""
    row = _load_version_row(
        tenant_store,
        space=space,
        request_id=request_id,
        artifact_id=artifact_id,
        version_id=version_id,
        allowed_project_ids=allowed_project_ids,
    )
    blob_relpath = str(row["blob_relpath"] or "").strip()
    if not blob_relpath:
        blob_relpath = f"gateway_artifacts/{artifact_id}/{version_id}.bin"

    data_dir = Path(tenant_store.data_dir).resolve()
    blob_path = (data_dir / blob_relpath).resolve()
    if blob_path != data_dir and data_dir not in blob_path.parents:
        raise GatewayContractError(
            status_code=503,
            code="CONTENT_DIGEST_MISMATCH",
            message="Artifact content path is invalid.",
            request_id=request_id,
        )
    try:
        raw_bytes = blob_path.read_bytes()
    except OSError as exc:
        raise GatewayContractError(
            status_code=503,
            code="CONTENT_DIGEST_MISMATCH",
            message="Artifact content is missing or unreadable.",
            request_id=request_id,
        ) from exc

    if sha256_hex(raw_bytes) != str(row["content_sha256"]) or str(
        len(raw_bytes)
    ) != str(row["byte_length"]):
        raise GatewayContractError(
            status_code=503,
            code="CONTENT_DIGEST_MISMATCH",
            message="Artifact content bytes do not match stored SHA-256 digest.",
            request_id=request_id,
        )

    now_iso = utc_now_rfc3339()
    meters = _build_meter_events(
        request_id=request_id,
        attempt_id=attempt_id,
        operation_id="artifact.download",
        observed_at=now_iso,
    )
    result: dict[str, Any] = {
        "artifact_id": str(row["artifact_id"]),
        "version_id": str(row["version_id"]),
        "bytes": raw_bytes,
        "media_type": str(row["media_type"]),
        "content_sha256": str(row["content_sha256"]),
        "byte_length": str(row["byte_length"]),
        "name": str(row["name"]),
    }
    return 200, result, meters


def _resolve_existing_link(
    row: sqlite3.Row,
    inp: DataDidLinkInput,
    *,
    request_id: str,
) -> dict[str, Any]:
    """处理已关联版本的幂等重放或凭证冲突。"""
    proof: dict[str, Any] = {}
    raw_proof = row["registration_proof_json"]
    if raw_proof:
        try:
            parsed = json.loads(str(raw_proof))
            if isinstance(parsed, dict):
                proof = parsed
        except (TypeError, ValueError):
            proof = {}
    stored_data_did = row["data_did"]
    stored_data_did_version = row["data_did_version"]
    same_link = (
        stored_data_did is not None
        and str(stored_data_did) == inp.data_did
        and stored_data_did_version is not None
        and int(stored_data_did_version) == inp.data_did_version
        and proof.get("transaction_hash") == inp.transaction_hash
        and proof.get("registration_request_id") == inp.registration_request_id
    )
    if not same_link:
        raise GatewayContractError(
            status_code=409,
            code="DATA_DID_LINK_CONFLICT",
            message=(
                "Artifact version is already linked to a different Data DID "
                "registration."
            ),
            request_id=request_id,
        )
    linked_at = proof.get("linked_at") or str(row["updated_at"])
    return {
        "artifact_id": str(row["artifact_id"]),
        "version_id": str(row["version_id"]),
        "data_did": str(stored_data_did),
        "data_did_version": int(stored_data_did_version or 0),
        "registration_status": "registered",
        "linked_at": str(linked_at),
    }


def op_artifact_link_data_did(
    tenant_store: VaultStore,
    *,
    space: dict[str, Any],
    request_id: str,
    attempt_id: str,
    artifact_id: str,
    version_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """artifact.link_data_did：将已最终确认的 Data DID 关联回写不可变版本。"""
    inp = _parse_model(DataDidLinkInput, raw_input, request_id)
    row = _load_version_row(
        tenant_store,
        space=space,
        request_id=request_id,
        artifact_id=artifact_id,
        version_id=version_id,
    )
    if inp.content_sha256 != str(row["content_sha256"]) or inp.byte_length != str(
        row["byte_length"]
    ):
        raise GatewayContractError(
            status_code=409,
            code="ARTIFACT_VERSION_CONFLICT",
            message=(
                "DataDidLinkInput content_sha256 or byte_length does not match "
                "the immutable artifact version."
            ),
            request_id=request_id,
        )

    now_iso = utc_now_rfc3339()
    meters = _build_meter_events(
        request_id=request_id,
        attempt_id=attempt_id,
        operation_id="artifact.link_data_did",
        observed_at=now_iso,
    )

    with tenant_store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        fresh = db.execute(
            """SELECT * FROM vault_artifact_versions
               WHERE artifact_id = ? AND version_id = ?""",
            (artifact_id, version_id),
        ).fetchone()
        if fresh is None:
            raise GatewayContractError(
                status_code=404,
                code="ARTIFACT_VERSION_NOT_FOUND",
                message="Artifact version not found.",
                request_id=request_id,
            )
        if (
            str(fresh["registration_status"]) == "registered"
            or fresh["data_did"] is not None
        ):
            # 已关联：同凭证幂等返回原 LinkResult，不同凭证 409 冲突
            return (
                200,
                _resolve_existing_link(fresh, inp, request_id=request_id),
                meters,
            )

        proof_payload = {**inp.model_dump(), "linked_at": now_iso}
        db.execute(
            """UPDATE vault_artifact_versions
               SET data_did = ?, data_did_version = ?, chain_id = ?,
                   registration_status = 'registered',
                   registration_proof_json = ?, updated_at = ?
               WHERE artifact_id = ? AND version_id = ?""",
            (
                inp.data_did,
                inp.data_did_version,
                inp.chain_id,
                json.dumps(proof_payload, ensure_ascii=False, separators=(",", ":")),
                now_iso,
                artifact_id,
                version_id,
            ),
        )

    return (
        200,
        {
            "artifact_id": artifact_id,
            "version_id": version_id,
            "data_did": inp.data_did,
            "data_did_version": inp.data_did_version,
            "registration_status": "registered",
            "linked_at": now_iso,
        },
        meters,
    )
