"""Gateway 文件预览、导入与异步任务控制操作实现。

覆盖 import.preview / import.create / job.status / job.retry / job.cancel
五个 operation_id。所有函数返回 ``(http_status, result_dict, meters)``，
由分发器统一封装为标准回执。
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import uuid
import zipfile
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import FastAPI
from pydantic import Field, ValidationError

from ..config import get_settings
from ..import_contracts import PARSER_VERSION
from ..storage import VaultStore
from .canonical import sha256_hex, utc_now_rfc3339
from .gateway_client import GatewayServiceClient, GatewayServiceError
from .ops_artifacts import ensure_artifact_schema, record_artifact_version
from .schemas import (
    DidStr,
    GatewayContractError,
    IdStr,
    StrictModel,
)

# 预览有效期与暂存目录（位于租户 data_dir 下）
PREVIEW_TTL_SECONDS = 30 * 60
STAGING_DIR_NAME = "gateway_import_staging"
DEFAULT_MAX_IMPORT_BYTES = 100 * 1024 * 1024

# 支持通用导入的文本格式及其扩展名、默认媒体类型
_FORMAT_EXTENSIONS = {
    "json": ".json",
    "jsonl": ".jsonl",
    "markdown": ".md",
    "text": ".txt",
    "html": ".html",
    "zip": ".zip",
}
_EXTENSION_FORMATS = {
    ".json": "json",
    ".jsonl": "jsonl",
    ".md": "markdown",
    ".markdown": "markdown",
    ".txt": "text",
    ".html": "html",
    ".htm": "html",
    ".zip": "zip",
}
_DEFAULT_MEDIA_TYPES = {
    "json": "application/json",
    "jsonl": "application/x-ndjson",
    "markdown": "text/markdown",
    "text": "text/plain",
    "html": "text/html",
    "zip": "application/zip",
    "binary": "application/octet-stream",
}

_PREVIEWS_SCHEMA = """
CREATE TABLE IF NOT EXISTS gateway_import_previews (
    preview_id TEXT PRIMARY KEY,
    space_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    transfer_id TEXT NOT NULL,
    source_json TEXT NOT NULL,
    filename TEXT NOT NULL,
    media_type TEXT NOT NULL,
    detected_format TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    byte_length TEXT NOT NULL,
    document_count INTEGER NOT NULL,
    importable INTEGER NOT NULL,
    warnings_json TEXT NOT NULL,
    raw_relpath TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""

_JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS gateway_jobs (
    job_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    batch_id TEXT,
    operation_id TEXT NOT NULL,
    status TEXT NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0,
    total INTEGER,
    candidate_count INTEGER NOT NULL DEFAULT 0,
    receipt_id TEXT,
    error_json TEXT,
    source_json TEXT,
    preview_id TEXT,
    extract_flag INTEGER NOT NULL DEFAULT 0,
    retryable INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_JOB_STATUS_BY_EXTRACTION = {
    "not_started": "accepted",
    "queued": "accepted",
    "running": "running",
    "extracted": "succeeded",
    "failed": "failed",
    "cancelled": "cancelled",
}


# --- 严格输入 Schema ---


class TransferSource(StrictModel):
    """ImportSource：已完成的 Gateway 传输。"""

    kind: Literal["transfer"]
    transfer_id: IdStr


class DataDidSource(StrictModel):
    """ImportSource：获准的 Data DID 及其准确版本。"""

    kind: Literal["data_did"]
    data_did: DidStr
    version: int = Field(ge=1)


ImportSource = Annotated[
    TransferSource | DataDidSource, Field(discriminator="kind")
]


class ImportPreviewInput(StrictModel):
    """import.preview 的严格输入 Schema（拒绝未声明字段）。"""

    source: ImportSource
    filename: str | None = Field(default=None, min_length=1, max_length=240)
    media_type: str | None = Field(default=None, min_length=3, max_length=120)


class ImportCreateInput(StrictModel):
    """import.create 的严格输入 Schema。"""

    source: ImportSource
    preview_id: IdStr | None = None
    extract: bool = False


class JobControlInput(StrictModel):
    """job.retry / job.cancel 的严格输入 Schema。"""

    reason: str | None = Field(default=None, max_length=500)


# --- 通用工具 ---


def ensure_imports_jobs_schema(tenant_store: VaultStore) -> None:
    """在租户库中增量初始化预览表与任务表（幂等）。"""
    with tenant_store.connect() as db:
        db.execute(_PREVIEWS_SCHEMA)
        db.execute(_JOBS_SCHEMA)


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


def _completed_meter(request_id: str, attempt_id: str) -> list[dict[str, str]]:
    """构造一次操作完成的计量事件列表。"""
    return [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")]


def _parse_model(
    model_cls: type[Any], raw_input: Any, request_id: str
) -> Any:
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


def _require_space_project(
    space: dict[str, Any], project_id: str, request_id: str
) -> str:
    """校验项目属于当前记忆空间并返回 space_id。"""
    space_id = space.get("space_id") if isinstance(space, dict) else None
    if not isinstance(space_id, str) or not space_id:
        raise GatewayContractError(
            status_code=404,
            code="SPACE_NOT_FOUND",
            message="Memory space not found.",
            request_id=request_id,
        )
    project_ids = {
        str(pid) for pid in (space.get("project_ids") or []) if pid is not None
    }
    if project_id not in project_ids:
        raise GatewayContractError(
            status_code=403,
            code="PROJECT_SCOPE_DENIED",
            message="project_id is outside the memory space scope.",
            request_id=request_id,
        )
    return space_id


def _max_import_bytes() -> int:
    """读取当前 Vault 配置的最大导入字节数。"""
    try:
        value = int(get_settings().max_import_bytes)
    except Exception:
        return DEFAULT_MAX_IMPORT_BYTES
    return value if value > 0 else DEFAULT_MAX_IMPORT_BYTES


def _check_payload_size(raw: bytes, request_id: str) -> None:
    """超过导入大小上限时抛出 413 PAYLOAD_TOO_LARGE。"""
    max_bytes = _max_import_bytes()
    if len(raw) > max_bytes:
        raise GatewayContractError(
            status_code=413,
            code="PAYLOAD_TOO_LARGE",
            message=f"Import file exceeds the {max_bytes} byte limit.",
            request_id=request_id,
        )


def _format_rfc3339(moment: datetime) -> str:
    """将时间格式化为秒级 UTC RFC 3339 字符串。"""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_rfc3339(value: Any) -> datetime | None:
    """解析 RFC 3339 时间；无法解析时返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _to_rfc3339(value: Any) -> str:
    """把数据库时间字段规整为 RFC 3339 字符串。"""
    if isinstance(value, datetime):
        return _format_rfc3339(value)
    parsed = _parse_rfc3339(value)
    if parsed is not None:
        return _format_rfc3339(parsed)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if "T" in text and not text.endswith("Z"):
            return f"{text}Z"
        return text
    return utc_now_rfc3339()


def _unpack_transfer_bytes(
    transfer_bytes: Any,
    request_id: str,
    *,
    verify_declared: bool = True,
) -> tuple[bytes, str, str]:
    """解析 (bytes, media_type, sha256) 三元组并计算实际摘要。"""
    if not isinstance(transfer_bytes, (tuple, list)) or len(transfer_bytes) != 3:
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message="transfer_bytes must be a (bytes, media_type, sha256) triple.",
            request_id=request_id,
        )
    raw, media_type, declared_sha = transfer_bytes
    if not isinstance(raw, (bytes, bytearray)):
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message="transfer_bytes payload must be bytes.",
            request_id=request_id,
        )
    raw_bytes = bytes(raw)
    computed = sha256_hex(raw_bytes)
    declared = str(declared_sha or "").strip().lower()
    if verify_declared and declared and declared != computed:
        raise GatewayContractError(
            status_code=503,
            code="CONTENT_DIGEST_MISMATCH",
            message="Transfer content does not match X-Content-SHA256 header.",
            request_id=request_id,
        )
    media = str(media_type or "").strip() or "application/octet-stream"
    return raw_bytes, media, computed


async def _resolve_source_bytes(
    *,
    tenant_app: FastAPI,
    gateway_client: GatewayServiceClient | None,
    transfer_id: str,
    request_id: str,
    transfer_bytes: tuple[bytes, str, str] | None,
) -> tuple[bytes, str, str]:
    """优先使用透传字节，否则通过 Gateway 服务客户端拉取暂存内容。"""
    if transfer_bytes is not None:
        return _unpack_transfer_bytes(transfer_bytes, request_id)
    client = gateway_client or getattr(
        getattr(tenant_app, "state", None), "gateway_client", None
    )
    if client is None or not hasattr(client, "download_transfer"):
        raise GatewayContractError(
            status_code=503,
            code="UPSTREAM_UNAVAILABLE",
            message="Gateway service client is not configured.",
            retryable=True,
            request_id=request_id,
        )
    if not transfer_id:
        raise GatewayContractError(
            status_code=422,
            code="INVALID_ARGUMENTS",
            message="transfer_id is required to fetch transfer content.",
            request_id=request_id,
        )
    try:
        result = await client.download_transfer(transfer_id, request_id)
    except GatewayServiceError as exc:
        raise GatewayContractError(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            retryable=exc.retryable,
            request_id=request_id,
        ) from exc
    except GatewayContractError:
        raise
    except Exception as exc:
        raise GatewayContractError(
            status_code=503,
            code="UPSTREAM_UNAVAILABLE",
            message="Gateway transfer download failed.",
            retryable=True,
            request_id=request_id,
        ) from exc
    return _unpack_transfer_bytes(result, request_id)


# --- 格式识别与解析 ---


def _decode_text(raw: bytes) -> str | None:
    """安全解码 UTF-8 文本；二进制或控制字符返回 None。"""
    if not raw:
        return ""
    if b"\x00" in raw:
        return None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    if any(
        (ord(ch) < 32 and ch not in "\t\n\r") or ord(ch) == 127 for ch in text
    ):
        return None
    return text


def _sniff_format(raw: bytes) -> str:
    """基于内容嗅探 JSON / HTML / Markdown / 纯文本格式。"""
    if not raw:
        return "text"
    if b"\x00" in raw:
        return "binary"
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "binary"
    stripped = text.strip()
    if not stripped:
        return "text"
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            json.loads(text)
        except (json.JSONDecodeError, ValueError):
            pass
        else:
            return "json"
    lines = [line for line in stripped.splitlines() if line.strip()]
    if len(lines) > 1:
        try:
            for line in lines[:20]:
                if not line.lstrip().startswith(("{", "[")):
                    raise ValueError
                json.loads(line)
        except (json.JSONDecodeError, ValueError):
            pass
        else:
            return "jsonl"
    lower = stripped[:4096].lower()
    html_markers = ("<!doctype html", "<html", "<head", "<body", "<div")
    if any(marker in lower for marker in html_markers):
        return "html"
    markdown_pattern = re.compile(
        r"(?m)^\s{0,3}(#{1,6}\s|[-*+]\s|\d+\.\s|>\s)"
    )
    if markdown_pattern.search(stripped) or "```" in stripped:
        return "markdown"
    return "text"


def _format_from_media_type(media_type: str | None) -> str | None:
    """将常见媒体类型映射为导入格式。"""
    if not media_type:
        return None
    mime = media_type.split(";", 1)[0].strip().lower()
    if "jsonl" in mime or "ndjson" in mime:
        return "jsonl"
    if "json" in mime:
        return "json"
    if "markdown" in mime:
        return "markdown"
    if "html" in mime:
        return "html"
    if "zip" in mime:
        return "zip"
    if mime == "text/plain":
        return "text"
    return None


def _json_document_count(data: Any) -> int:
    """统计 JSON 导入内容中的文档/消息条数。"""
    if isinstance(data, dict):
        messages = data.get("messages")
        if isinstance(messages, list):
            return len(messages)
        return 1
    if isinstance(data, list):
        return len(data)
    return 1


def _analyze_format(
    raw: bytes, detected_format: str
) -> tuple[int, bool, list[dict[str, str]]]:
    """按格式解析文档数量、可导入性与告警列表。"""
    if detected_format in {"binary", "unknown"}:
        return (
            0,
            False,
            [
                {
                    "code": "UNSUPPORTED_IMPORT_FORMAT",
                    "message": "The file content is binary or not a supported format.",
                }
            ],
        )
    if detected_format == "zip":
        try:
            with zipfile.ZipFile(BytesIO(raw)) as archive:
                names = [
                    name
                    for name in archive.namelist()
                    if not name.endswith("/")
                    and Path(name).suffix.lower() in {".json", ".md", ".txt"}
                ]
        except (zipfile.BadZipFile, OSError):
            return (
                0,
                False,
                [
                    {
                        "code": "UNSUPPORTED_IMPORT_FORMAT",
                        "message": "Invalid ZIP archive.",
                    }
                ],
            )
        if not names:
            return (
                0,
                False,
                [
                    {
                        "code": "EMPTY_IMPORT",
                        "message": "ZIP archive contains no supported files.",
                    }
                ],
            )
        return len(names), True, []
    text = _decode_text(raw)
    if text is None:
        return (
            0,
            False,
            [
                {
                    "code": "UNSUPPORTED_IMPORT_FORMAT",
                    "message": "The file content is binary or not valid UTF-8 text.",
                }
            ],
        )
    if detected_format == "json":
        if not text.strip():
            return (
                0,
                False,
                [{"code": "EMPTY_IMPORT", "message": "The JSON file is empty."}],
            )
        try:
            count = _json_document_count(json.loads(text))
        except (json.JSONDecodeError, ValueError) as exc:
            return (
                0,
                False,
                [
                    {
                        "code": "IMPORT_PARSE_FAILED",
                        "message": f"Invalid JSON content: {exc}",
                    }
                ],
            )
        if count <= 0:
            return (
                0,
                False,
                [
                    {
                        "code": "EMPTY_IMPORT",
                        "message": "The JSON file has no documents.",
                    }
                ],
            )
        return count, True, []
    if detected_format == "jsonl":
        lines = [line for line in text.splitlines() if line.strip()]
        if not lines:
            return (
                0,
                False,
                [{"code": "EMPTY_IMPORT", "message": "The JSONL file is empty."}],
            )
        return len(lines), True, []
    if detected_format in {"markdown", "text", "html"}:
        if not text.strip():
            return (
                0,
                False,
                [{"code": "EMPTY_IMPORT", "message": "The import file is empty."}],
            )
        return 1, True, []
    return (
        0,
        False,
        [
            {
                "code": "UNSUPPORTED_IMPORT_FORMAT",
                "message": "The file format is not supported for import.",
            }
        ],
    )


def _detect_import_format(
    filename: str | None, raw: bytes, media_type: str | None
) -> tuple[str, int, bool, list[dict[str, str]]]:
    """识别导入格式并返回 (detected_format, document_count, importable, warnings)。"""
    suffix = Path((filename or "").replace("\\", "/")).suffix.lower()
    detected_format = _EXTENSION_FORMATS.get(suffix)
    if detected_format is None:
        detected_format = _format_from_media_type(media_type)
    if detected_format is None:
        detected_format = _sniff_format(raw)
    count, importable, warnings = _analyze_format(raw, detected_format)
    if not importable and detected_format not in {"binary", "unknown"}:
        sniffed = _sniff_format(raw)
        if sniffed == "binary" or sniffed in {"json", "jsonl"}:
            detected_format = sniffed
    return detected_format, count, importable, warnings


def _safe_filename(filename: str | None, detected_format: str) -> str:
    """生成安全的归档文件名，缺省时按识别格式补全扩展名。"""
    raw_name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    fallback_ext = _FORMAT_EXTENSIONS.get(detected_format, ".txt")
    if not raw_name:
        return f"upload{fallback_ext}"
    sanitized = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._")
    return sanitized[:180] or f"upload{fallback_ext}"


def _resolve_media_type(
    declared: str | None, fallback: str | None, detected_format: str
) -> str:
    """确定入库媒体类型：显式声明优先，其次回退值，最后按格式推断。"""
    for candidate in (declared, fallback):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return _DEFAULT_MEDIA_TYPES.get(detected_format, "application/octet-stream")


def _staging_relpath(preview_id: str) -> str:
    """返回预览原字节在租户目录下的相对路径。"""
    return f"{STAGING_DIR_NAME}/{preview_id}.bin"


def _staging_file(store: VaultStore, preview_id: str) -> Path:
    """返回预览原字节的暂存绝对路径。"""
    return store.data_dir / STAGING_DIR_NAME / f"{preview_id}.bin"


def _write_staging_bytes(store: VaultStore, preview_id: str, raw: bytes) -> str:
    """把预览原字节写入租户暂存目录并返回相对路径。"""
    staging_dir = store.data_dir / STAGING_DIR_NAME
    staging_dir.mkdir(parents=True, exist_ok=True)
    target = _staging_file(store, preview_id)
    target.write_bytes(raw)
    return _staging_relpath(preview_id)


def _load_preview_row(
    store: VaultStore,
    *,
    preview_id: str,
    space_id: str,
    project_id: str,
    request_id: str,
) -> sqlite3.Row:
    """读取预览记录并校验空间与项目归属。"""
    with store.connect() as db:
        row = db.execute(
            "SELECT * FROM gateway_import_previews WHERE preview_id = ?",
            (preview_id,),
        ).fetchone()
    if row is None:
        raise GatewayContractError(
            status_code=404,
            code="PREVIEW_NOT_FOUND",
            message="Import preview not found.",
            request_id=request_id,
        )
    if (
        str(row["space_id"]) != space_id
        or str(row["project_id"]) != project_id
    ):
        raise GatewayContractError(
            status_code=403,
            code="PROJECT_SCOPE_DENIED",
            message="Import preview belongs to another project scope.",
            request_id=request_id,
        )
    return row


def _read_preview_bytes(
    store: VaultStore, row: sqlite3.Row, request_id: str
) -> bytes:
    """从租户暂存目录读取预览原字节并校验完整性。"""
    relpath = str(row["raw_relpath"] or "")
    root = store.data_dir.resolve()
    candidate = (store.data_dir / relpath).resolve()
    if (
        not relpath
        or not candidate.is_relative_to(root)
        or not candidate.is_file()
    ):
        raise GatewayContractError(
            status_code=409,
            code="PREVIEW_EXPIRED",
            message="Preview content is no longer available; run import.preview again.",
            request_id=request_id,
        )
    raw = candidate.read_bytes()
    if sha256_hex(raw) != str(row["content_sha256"]):
        raise GatewayContractError(
            status_code=409,
            code="PREVIEW_CONTENT_CHANGED",
            message="Staged preview content no longer matches its digest.",
            request_id=request_id,
        )
    return raw


def _source_json(inp: ImportPreviewInput | ImportCreateInput) -> str:
    """把严格校验后的 source 序列化为紧凑 JSON。"""
    return json.dumps(
        inp.source.model_dump(),
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _import_artifact_source(
    inp: ImportPreviewInput | ImportCreateInput, *, transfer_id: str | None = None
) -> tuple[str, str, str]:
    """返回导入原件的 (source_kind, source_ref_id, source_uri)。"""
    if isinstance(inp.source, TransferSource):
        effective_id = (transfer_id or inp.source.transfer_id or "").strip()
        return (
            "gateway_import",
            effective_id[:256],
            f"gateway-transfer://{effective_id}",
        )
    data_did = str(inp.source.data_did)
    return "gateway_import", data_did[:256], data_did


def _record_import_artifact(
    store: VaultStore,
    *,
    batch_id: str,
    space_id: str,
    project_id: str,
    raw_bytes: bytes,
    safe_name: str,
    media_type: str,
    source_kind: str,
    source_ref_id: str,
    source_uri: str,
) -> dict[str, Any]:
    """把导入原件登记为不可变 artifact 版本（artifact_id 与批次一致）。"""
    return record_artifact_version(
        store,
        artifact_id=batch_id,
        version_id="v1",
        space_id=space_id,
        project_id=project_id,
        kind="document",
        name=(safe_name.strip() or "upload.bin")[:240],
        media_type=media_type,
        raw_bytes=raw_bytes,
        source_kind=source_kind,
        source_ref_id=source_ref_id,
        source_uri=source_uri,
    )


def _ensure_existing_import_artifact(
    store: VaultStore,
    *,
    job_row: sqlite3.Row,
    space_id: str,
    project_id: str,
    inp: ImportCreateInput,
    transfer_id: str | None,
    request_id: str,
) -> None:
    """幂等重放时复用既有导入原件版本；缺失则从归档批次补齐。"""
    batch_id = str(job_row["batch_id"] or "")
    if not batch_id:
        return
    ensure_artifact_schema(store)
    with store.connect() as db:
        existing = db.execute(
            """SELECT 1 FROM vault_artifact_versions
               WHERE artifact_id = ? AND version_id = 'v1'""",
            (batch_id,),
        ).fetchone()
        if existing is not None:
            return
        batch = db.execute(
            "SELECT * FROM import_batches WHERE id = ?", (batch_id,)
        ).fetchone()
        evidence = db.execute(
            """SELECT media_type, original_name FROM evidence_files
               WHERE batch_id = ? LIMIT 1""",
            (batch_id,),
        ).fetchone()
    if batch is None:
        raise GatewayContractError(
            status_code=404,
            code="IMPORT_BATCH_NOT_FOUND",
            message="Linked import batch was not found.",
            request_id=request_id,
        )
    raw_relpath = str(batch["raw_relpath"] or "")
    data_dir = store.data_dir.resolve()
    target = (store.data_dir / raw_relpath).resolve()
    if (
        not raw_relpath
        or not target.is_relative_to(data_dir)
        or not target.is_file()
    ):
        raise GatewayContractError(
            status_code=503,
            code="CONTENT_DIGEST_MISMATCH",
            message="Archived import content is missing or unreadable.",
            request_id=request_id,
        )
    raw = target.read_bytes()
    if sha256_hex(raw) != str(batch["file_sha256"]):
        raise GatewayContractError(
            status_code=503,
            code="CONTENT_DIGEST_MISMATCH",
            message="Archived import content does not match stored SHA-256 digest.",
            request_id=request_id,
        )
    safe_name = str(
        (evidence["original_name"] if evidence and evidence["original_name"] else None)
        or batch["original_filename"]
        or "upload.bin"
    )
    media_type = str(
        (evidence["media_type"] if evidence and evidence["media_type"] else None)
        or "application/octet-stream"
    )
    source_kind, source_ref_id, source_uri = _import_artifact_source(
        inp, transfer_id=transfer_id
    )
    _record_import_artifact(
        store,
        batch_id=batch_id,
        space_id=space_id,
        project_id=project_id,
        raw_bytes=raw,
        safe_name=safe_name,
        media_type=media_type,
        source_kind=source_kind,
        source_ref_id=source_ref_id,
        source_uri=source_uri,
    )


def _parse_error_json(value: Any) -> dict[str, Any] | None:
    """解析 gateway_jobs.error_json 为字典。"""
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(str(value))
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _row_to_job_view(row: sqlite3.Row) -> dict[str, Any]:
    """把 gateway_jobs 行转换为契约标准 JobView。"""
    total = row["total"]
    batch_id = row["batch_id"]
    receipt_id = row["receipt_id"]
    return {
        "job_id": str(row["job_id"]),
        "request_id": str(row["request_id"]),
        "space_id": str(row["space_id"]),
        "project_id": str(row["project_id"]),
        "batch_id": str(batch_id) if batch_id is not None else None,
        "operation_id": str(row["operation_id"]),
        "status": str(row["status"]),
        "progress": {
            "processed": int(row["processed"] or 0),
            "total": int(total) if total is not None else None,
        },
        "candidate_count": int(row["candidate_count"] or 0),
        "receipt_id": str(receipt_id) if receipt_id is not None else None,
        "error": _parse_error_json(row["error_json"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _space_id_set(spaces: list[dict[str, Any]]) -> set[str]:
    """提取允许访问的空间 ID 集合。"""
    return {
        str(space["space_id"])
        for space in (spaces or [])
        if isinstance(space, dict) and space.get("space_id")
    }


def _find_space_for_project(
    spaces: list[dict[str, Any]], project_id: str
) -> dict[str, Any] | None:
    """按项目归属在允许空间列表中定位记忆空间。"""
    for space in spaces or []:
        if not isinstance(space, dict):
            continue
        project_ids = {
            str(pid) for pid in (space.get("project_ids") or [])
            if pid is not None
        }
        if project_id in project_ids:
            return space
    return None


def _validate_job_id(job_id: str, request_id: str) -> str:
    """校验任务 ID 的基本形态（1-128 字符）。"""
    if not isinstance(job_id, str) or not job_id.strip() or len(job_id) > 128:
        raise GatewayContractError(
            status_code=422,
            code="INVALID_ARGUMENTS",
            message="job_id must be a 1-128 character string.",
            request_id=request_id,
        )
    return job_id


def _batch_fallback_view(
    store: VaultStore,
    *,
    spaces: list[dict[str, Any]],
    job_id: str,
    request_id: str,
) -> dict[str, Any]:
    """按 extract_<batch_id> 或 batch_id 从 import_batches 还原 JobView。"""
    batch_id = job_id[len("extract_") :] if job_id.startswith("extract_") else job_id
    with store.connect() as db:
        batch = db.execute(
            "SELECT * FROM import_batches WHERE id = ?", (batch_id,)
        ).fetchone()
    if batch is None:
        raise GatewayContractError(
            status_code=404,
            code="JOB_NOT_FOUND",
            message="Job not found.",
            request_id=request_id,
        )
    project_id = str(batch["project_id"])
    space = _find_space_for_project(spaces, project_id)
    if space is None:
        raise GatewayContractError(
            status_code=403,
            code="JOB_ACCESS_DENIED",
            message="Not authorized to access this job.",
            request_id=request_id,
        )
    space_id = str(space["space_id"])
    with store.connect() as db:
        candidate_count = int(
            db.execute(
                "SELECT COUNT(*) FROM candidates WHERE batch_id = ?", (batch_id,)
            ).fetchone()[0]
            or 0
        )
    legacy_status = str(batch["extraction_status"] or "not_started")
    job_status = _JOB_STATUS_BY_EXTRACTION.get(legacy_status, "accepted")
    total_messages = int(batch["message_count"] or 0)
    total: int | None = total_messages if total_messages > 0 else None
    processed = total_messages if legacy_status == "extracted" else 0
    error: dict[str, Any] | None = None
    if legacy_status == "failed":
        error = {
            "code": str(batch["error_code"] or "EXTRACTION_FAILED"),
            "message": str(batch["error_message"] or "Extraction failed."),
            "retryable": True,
        }
    operation_id = (
        "capture.extract" if job_id.startswith("extract_") else "import.create"
    )
    return {
        "job_id": job_id,
        "request_id": request_id,
        "space_id": space_id,
        "project_id": project_id,
        "batch_id": batch_id,
        "operation_id": operation_id,
        "status": job_status,
        "progress": {"processed": processed, "total": total},
        "candidate_count": candidate_count,
        "receipt_id": None,
        "error": error,
        "created_at": _to_rfc3339(batch["created_at"]),
        "updated_at": utc_now_rfc3339(),
    }


# --- 五个业务操作 ---


async def op_import_preview(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_id: str,
    transfer_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
    gateway_client: GatewayServiceClient | None = None,
    transfer_bytes: tuple[bytes, str, str] | None = None,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """import.preview：拉取并嗅探来源文件，生成限时导入预览。"""
    inp = _parse_model(ImportPreviewInput, raw_input, request_id)
    space_id = _require_space_project(space, project_id, request_id)
    store = _store_of(tenant_app)
    ensure_imports_jobs_schema(store)

    effective_transfer_id = transfer_id or ""
    if isinstance(inp.source, TransferSource):
        effective_transfer_id = effective_transfer_id or inp.source.transfer_id

    raw, remote_media_type, computed_sha = await _resolve_source_bytes(
        tenant_app=tenant_app,
        gateway_client=gateway_client,
        transfer_id=effective_transfer_id,
        request_id=request_id,
        transfer_bytes=transfer_bytes,
    )
    _check_payload_size(raw, request_id)

    declared_media_type = inp.media_type or remote_media_type
    detected_format, document_count, importable, warnings = _detect_import_format(
        inp.filename, raw, declared_media_type
    )
    media_type = _resolve_media_type(
        inp.media_type, remote_media_type, detected_format
    )
    filename = _safe_filename(inp.filename, detected_format)

    preview_id = f"prev_{uuid.uuid4().hex[:24]}"
    now = datetime.now(UTC)
    created_at = _format_rfc3339(now)
    expires_at = _format_rfc3339(now + timedelta(seconds=PREVIEW_TTL_SECONDS))
    raw_relpath = _write_staging_bytes(store, preview_id, raw)

    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO gateway_import_previews
               (preview_id, space_id, project_id, transfer_id, source_json,
                filename, media_type, detected_format, content_sha256,
                byte_length, document_count, importable, warnings_json,
                raw_relpath, expires_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                preview_id,
                space_id,
                project_id,
                effective_transfer_id,
                _source_json(inp),
                filename,
                media_type,
                detected_format,
                computed_sha,
                str(len(raw)),
                document_count,
                1 if importable else 0,
                json.dumps(warnings, ensure_ascii=False, separators=(",", ":")),
                raw_relpath,
                expires_at,
                created_at,
            ),
        )

    preview = {
        "preview_id": preview_id,
        "project_id": project_id,
        "detected_format": detected_format,
        "content_sha256": computed_sha,
        "document_count": document_count,
        "importable": importable,
        "warnings": warnings,
        "expires_at": expires_at,
    }
    return 200, preview, _completed_meter(request_id, attempt_id)


async def op_import_create(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_id: str,
    transfer_id: str | None,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
    gateway_client: GatewayServiceClient | None = None,
    transfer_bytes: tuple[bytes, str, str] | None = None,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """import.create：校验预览与来源内容，写入入库批次并创建异步任务。"""
    inp = _parse_model(ImportCreateInput, raw_input, request_id)
    space_id = _require_space_project(space, project_id, request_id)
    store = _store_of(tenant_app)
    ensure_imports_jobs_schema(store)

    # 幂等重放：同一 request_id 复用既有导入任务与原件版本，不重复归档。
    with store.connect() as db:
        existing_job = db.execute(
            """SELECT * FROM gateway_jobs
               WHERE request_id = ? AND operation_id = 'import.create'
               ORDER BY created_at ASC, rowid ASC LIMIT 1""",
            (request_id,),
        ).fetchone()
    if existing_job is not None:
        if (
            str(existing_job["space_id"]) != space_id
            or str(existing_job["project_id"]) != project_id
            or str(existing_job["source_json"] or "") != _source_json(inp)
            or str(existing_job["preview_id"] or "") != (inp.preview_id or "")
            or int(existing_job["extract_flag"] or 0) != (1 if inp.extract else 0)
        ):
            raise GatewayContractError(
                status_code=409,
                code="IDEMPOTENCY_CONFLICT",
                message="request_id was already used for a different import request.",
                request_id=request_id,
            )
        _ensure_existing_import_artifact(
            store,
            job_row=existing_job,
            space_id=space_id,
            project_id=project_id,
            inp=inp,
            transfer_id=transfer_id,
            request_id=request_id,
        )
        with store.connect() as db:
            batch_meta = db.execute(
                """SELECT file_size, message_count FROM import_batches
                   WHERE id = ?""",
                (existing_job["batch_id"],),
            ).fetchone()
        file_size = int(batch_meta["file_size"] or 0) if batch_meta else 0
        document_total = (
            int(batch_meta["message_count"] or 0) if batch_meta else 0
        )
        return (
            202,
            _row_to_job_view(existing_job),
            [
                _meter(
                    request_id, attempt_id, "accepted_record_count", "record", "1"
                ),
                _meter(
                    request_id,
                    attempt_id,
                    "ingested_bytes",
                    "byte",
                    str(file_size),
                ),
                _meter(
                    request_id,
                    attempt_id,
                    "document_count",
                    "document",
                    str(document_total),
                ),
            ],
        )

    preview_id = inp.preview_id
    preview_row: sqlite3.Row | None = None
    if preview_id is not None:
        preview_row = _load_preview_row(
            store,
            preview_id=preview_id,
            space_id=space_id,
            project_id=project_id,
            request_id=request_id,
        )
        expires_at = _parse_rfc3339(preview_row["expires_at"])
        if expires_at is None or datetime.now(UTC) >= expires_at:
            raise GatewayContractError(
                status_code=409,
                code="PREVIEW_EXPIRED",
                message="Import preview has expired; run import.preview again.",
                request_id=request_id,
            )
        preview_sha = str(preview_row["content_sha256"])
        if transfer_bytes is not None:
            raw, provided_media, computed_sha = _unpack_transfer_bytes(
                transfer_bytes, request_id, verify_declared=False
            )
            if computed_sha != preview_sha:
                raise GatewayContractError(
                    status_code=409,
                    code="PREVIEW_CONTENT_CHANGED",
                    message="Transfer content changed since the preview was created.",
                    request_id=request_id,
                )
            _check_payload_size(raw, request_id)
            filename = str(preview_row["filename"])
            media_type = _resolve_media_type(
                None,
                str(preview_row["media_type"]) or provided_media,
                str(preview_row["detected_format"]),
            )
        else:
            raw = _read_preview_bytes(store, preview_row, request_id)
            _check_payload_size(raw, request_id)
            computed_sha = preview_sha
            filename = str(preview_row["filename"])
            media_type = str(preview_row["media_type"])
        if not int(preview_row["importable"] or 0):
            raise GatewayContractError(
                status_code=422,
                code="IMPORT_NOT_SUPPORTED",
                message="The previewed file is not importable.",
                request_id=request_id,
            )
        detected_format = str(preview_row["detected_format"])
        document_count = int(preview_row["document_count"] or 0)
    else:
        effective_transfer_id = transfer_id or ""
        if isinstance(inp.source, TransferSource):
            effective_transfer_id = (
                effective_transfer_id or inp.source.transfer_id
            )
        raw, remote_media_type, computed_sha = await _resolve_source_bytes(
            tenant_app=tenant_app,
            gateway_client=gateway_client,
            transfer_id=effective_transfer_id,
            request_id=request_id,
            transfer_bytes=transfer_bytes,
        )
        _check_payload_size(raw, request_id)
        detected_format, document_count, importable, _warnings = (
            _detect_import_format(None, raw, remote_media_type)
        )
        if not importable:
            raise GatewayContractError(
                status_code=422,
                code="IMPORT_NOT_SUPPORTED",
                message="Import file format is not supported.",
                request_id=request_id,
            )
        filename = _safe_filename(None, detected_format)
        media_type = _resolve_media_type(
            None, remote_media_type, detected_format
        )

    batch_id = uuid.uuid4().hex
    job_id = f"job_{uuid.uuid4().hex[:24]}"
    safe_name = _safe_filename(filename, detected_format)
    raw_relpath = f"evidence/{batch_id}/{safe_name}"
    batch_dir = store.evidence_dir / batch_id
    target = store.evidence_dir / batch_id / safe_name
    now_iso = utc_now_rfc3339()
    try:
        batch_dir.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        identity = store.get_identity()
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO import_batches
                   (id, source_name, file_sha256, namespace, status,
                    extraction_status, source_type, original_filename,
                    file_size, parser_version, conversation_count,
                    message_count, duplicate_message_count, raw_relpath,
                    archived_at, app_id, project_id, user_id, agent_id,
                    umif_record_count)
                   VALUES (?, ?, ?, ?, 'archived', 'not_started', 'generic',
                           ?, ?, ?, 1, ?, 0, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    batch_id,
                    safe_name,
                    computed_sha,
                    project_id,
                    safe_name,
                    len(raw),
                    PARSER_VERSION,
                    document_count,
                    raw_relpath,
                    now_iso,
                    identity["app_id"],
                    project_id,
                    identity["user_id"],
                    identity["agent_id"],
                    document_count,
                ),
            )
            db.execute(
                """INSERT INTO evidence_files
                   (id, batch_id, relative_path, sha256, media_type,
                    original_name)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    uuid.uuid4().hex,
                    batch_id,
                    raw_relpath,
                    computed_sha,
                    media_type,
                    safe_name,
                ),
            )
            db.execute(
                """INSERT INTO gateway_jobs
                   (job_id, request_id, space_id, project_id, batch_id,
                    operation_id, status, processed, total, candidate_count,
                    receipt_id, error_json, source_json, preview_id,
                    extract_flag, retryable, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 'import.create', 'accepted', 0,
                           ?, 0, NULL, NULL, ?, ?, ?, 1, ?, ?)""",
                (
                    job_id,
                    request_id,
                    space_id,
                    project_id,
                    batch_id,
                    document_count,
                    _source_json(inp),
                    preview_id,
                    1 if inp.extract else 0,
                    now_iso,
                    now_iso,
                ),
            )
    except Exception:
        shutil.rmtree(batch_dir, ignore_errors=True)
        raise

    artifact_transfer_id = transfer_id
    if artifact_transfer_id is None and preview_row is not None:
        artifact_transfer_id = str(preview_row["transfer_id"] or "") or None
    source_kind, source_ref_id, source_uri = _import_artifact_source(
        inp, transfer_id=artifact_transfer_id
    )
    _record_import_artifact(
        store,
        batch_id=batch_id,
        space_id=space_id,
        project_id=project_id,
        raw_bytes=raw,
        safe_name=safe_name,
        media_type=media_type,
        source_kind=source_kind,
        source_ref_id=source_ref_id,
        source_uri=source_uri,
    )

    job_view = {
        "job_id": job_id,
        "request_id": request_id,
        "space_id": space_id,
        "project_id": project_id,
        "batch_id": batch_id,
        "operation_id": "import.create",
        "status": "accepted",
        "progress": {"processed": 0, "total": document_count},
        "candidate_count": 0,
        "receipt_id": None,
        "error": None,
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    meters = [
        _meter(request_id, attempt_id, "accepted_record_count", "record", "1"),
        _meter(request_id, attempt_id, "ingested_bytes", "byte", str(len(raw))),
        _meter(
            request_id, attempt_id, "document_count", "document", str(document_count)
        ),
    ]
    return 202, job_view, meters


async def op_job_status(
    tenant_app: FastAPI,
    *,
    spaces: list[dict[str, Any]],
    job_id: str,
    request_id: str,
    attempt_id: str,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """job.status：查询导入或提取任务状态（兼容 extract_<batch_id>）。"""
    job_id = _validate_job_id(job_id, request_id)
    store = _store_of(tenant_app)
    ensure_imports_jobs_schema(store)
    allowed_space_ids = _space_id_set(spaces)

    with store.connect() as db:
        row = db.execute(
            "SELECT * FROM gateway_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
    if row is not None:
        if str(row["space_id"]) not in allowed_space_ids:
            raise GatewayContractError(
                status_code=403,
                code="JOB_ACCESS_DENIED",
                message="Not authorized to access this job.",
                request_id=request_id,
            )
        return (
            200,
            _row_to_job_view(row),
            _completed_meter(request_id, attempt_id),
        )

    view = _batch_fallback_view(
        store,
        spaces=spaces,
        job_id=job_id,
        request_id=request_id,
    )
    return 200, view, _completed_meter(request_id, attempt_id)


async def op_job_retry(
    tenant_app: FastAPI,
    *,
    spaces: list[dict[str, Any]],
    job_id: str,
    target_request_id: str | None,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """job.retry：复用已完成结果，或将可重试任务置回 accepted。"""
    _parse_model(JobControlInput, raw_input, request_id)
    job_id = _validate_job_id(job_id, request_id)
    store = _store_of(tenant_app)
    ensure_imports_jobs_schema(store)
    allowed_space_ids = _space_id_set(spaces)

    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM gateway_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        if row is None:
            raise GatewayContractError(
                status_code=404,
                code="JOB_NOT_FOUND",
                message="Job not found.",
                request_id=request_id,
            )
        if str(row["space_id"]) not in allowed_space_ids:
            raise GatewayContractError(
                status_code=403,
                code="JOB_ACCESS_DENIED",
                message="Not authorized to access this job.",
                request_id=request_id,
            )
        status = str(row["status"])
        if status == "succeeded":
            return (
                200,
                _row_to_job_view(row),
                _completed_meter(request_id, attempt_id),
            )
        if status in {"running", "accepted"} or int(row["retryable"] or 0) == 0:
            raise GatewayContractError(
                status_code=409,
                code="JOB_NOT_RETRYABLE",
                message="Job cannot be retried in its current state.",
                request_id=request_id,
            )
        if status not in {"failed", "cancelled", "partial"}:
            raise GatewayContractError(
                status_code=409,
                code="JOB_NOT_RETRYABLE",
                message="Job cannot be retried in its current state.",
                request_id=request_id,
            )
        resume_request_id = str(row["request_id"])
        if target_request_id is not None:
            if (
                not isinstance(target_request_id, str)
                or not target_request_id.strip()
                or len(target_request_id) > 128
            ):
                raise GatewayContractError(
                    status_code=422,
                    code="INVALID_ARGUMENTS",
                    message="target_request_id must be a 1-128 character string.",
                    request_id=request_id,
                )
            resume_request_id = target_request_id
        now_iso = utc_now_rfc3339()
        cursor = db.execute(
            """UPDATE gateway_jobs
               SET status = 'accepted', request_id = ?, error_json = NULL,
                   updated_at = ?
               WHERE job_id = ? AND status = ? AND retryable = 1""",
            (resume_request_id, now_iso, job_id, status),
        )
        if cursor.rowcount == 0:
            raise GatewayContractError(
                status_code=409,
                code="JOB_NOT_RETRYABLE",
                message="Job cannot be retried in its current state.",
                request_id=request_id,
            )
        updated = db.execute(
            "SELECT * FROM gateway_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()

    assert updated is not None
    return (
        202,
        _row_to_job_view(updated),
        _completed_meter(request_id, attempt_id),
    )


async def op_job_cancel(
    tenant_app: FastAPI,
    *,
    spaces: list[dict[str, Any]],
    job_id: str,
    target_request_id: str | None,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """job.cancel：终态直接返回原视图，运行中任务原子置为 cancelled。"""
    _parse_model(JobControlInput, raw_input, request_id)
    job_id = _validate_job_id(job_id, request_id)
    store = _store_of(tenant_app)
    ensure_imports_jobs_schema(store)
    allowed_space_ids = _space_id_set(spaces)

    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM gateway_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        if row is None:
            raise GatewayContractError(
                status_code=404,
                code="JOB_NOT_FOUND",
                message="Job not found.",
                request_id=request_id,
            )
        if str(row["space_id"]) not in allowed_space_ids:
            raise GatewayContractError(
                status_code=403,
                code="JOB_ACCESS_DENIED",
                message="Not authorized to access this job.",
                request_id=request_id,
            )
        status = str(row["status"])
        if status in {"succeeded", "failed", "cancelled"}:
            return (
                200,
                _row_to_job_view(row),
                _completed_meter(request_id, attempt_id),
            )
        if status in {"accepted", "running"}:
            now_iso = utc_now_rfc3339()
            db.execute(
                """UPDATE gateway_jobs
                   SET status = 'cancelled', updated_at = ?
                   WHERE job_id = ? AND status IN ('accepted', 'running')""",
                (now_iso, job_id),
            )
            row = db.execute(
                "SELECT * FROM gateway_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
    assert row is not None
    return (
        200,
        _row_to_job_view(row),
        _completed_meter(request_id, attempt_id),
    )
