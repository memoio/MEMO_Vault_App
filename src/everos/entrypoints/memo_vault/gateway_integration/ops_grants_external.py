"""记忆授权（grant.*）、固定记忆包（pack.*）与 Agent 委托读取（memory.search/get, evidence.get, context.build, capability.list）。"""

from __future__ import annotations

import json
import uuid
from typing import Annotated, Any, Literal

from fastapi import FastAPI
from pydantic import Field, StringConstraints, ValidationError

from everos.infra.memo_vault_gateway import DuplicateGrantError, RepositoryDeniedError
from everos.service.memo_vault_export_contracts import GatewayError, GrantCreate

from ..contracts import PackExportRequest, PackPreviewRequest
from ..gateway_runtime import to_pack_sources
from ..memory_pack import MemoryPackError, MemoryPackService
from ..storage import VaultStore
from .canonical import sha256_hex, utc_now_rfc3339
from .schemas import (
    CursorStr,
    DelegationClaims,
    DidStr,
    GatewayContractError,
    IdStr,
    MemoryIdStr,
    Sha256Str,
    StrictModel,
)
from .store import GatewayIntegrationStore

ExternalKind = Literal["fact", "episode", "profile"]

GATEWAY_TO_VAULT_OP: dict[str, str] = {
    "memory.search": "search_memory",
    "memory.get": "get_memory",
    "evidence.get": "get_evidence",
    "context.build": "build_context",
    "pack.info": "get_pack_info",
    "pack.deliver": "read_memory_pack",
}
VAULT_TO_GATEWAY_OP: dict[str, str] = {v: k for k, v in GATEWAY_TO_VAULT_OP.items()}

_GRANT_META_SCHEMA = """
CREATE TABLE IF NOT EXISTS gateway_grant_meta (
    grant_id TEXT PRIMARY KEY,
    grant_revision INTEGER NOT NULL DEFAULT 1,
    owner_memo_did TEXT NOT NULL,
    space_id TEXT NOT NULL,
    subject_type TEXT NOT NULL,
    subject_did TEXT,
    subject_app_id TEXT,
    subject_memo_did TEXT,
    subject_label TEXT NOT NULL DEFAULT '',
    purpose TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vault_pack_deliveries (
    pack_id TEXT PRIMARY KEY,
    grant_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    media_type TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    byte_length TEXT NOT NULL,
    rendered_content TEXT NOT NULL,
    pack_info_json TEXT NOT NULL,
    consumed_at TEXT NOT NULL
);
"""


def ensure_grant_meta_schema(tenant_store: VaultStore) -> None:
    with tenant_store.connect() as db:
        db.executescript(_GRANT_META_SCHEMA)


# --- 严格输入 Schema ---


class GrantSubjectMemo(StrictModel):
    subject_type: Literal["memo"]
    subject_did: DidStr


class GrantSubjectAgent(StrictModel):
    subject_type: Literal["agent"]
    subject_did: DidStr


class GrantSubjectApp(StrictModel):
    subject_type: Literal["app"]
    app_id: IdStr
    subject_memo_did: DidStr


GrantSubjectInput = GrantSubjectMemo | GrantSubjectAgent | GrantSubjectApp


class GrantListInput(StrictModel):
    bucket: Literal["all", "active", "history"] = "all"
    cursor: CursorStr | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 20


class GrantCreateInput(StrictModel):
    subject: GrantSubjectInput
    subject_label: Annotated[str, StringConstraints(max_length=120)] | None = None
    purpose: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    mode: Literal["live_scope", "approved_pack"]
    kinds: list[ExternalKind] = Field(
        default_factory=lambda: ["fact", "episode", "profile"]
    )
    operations: list[str] = Field(min_length=1, max_length=8)
    expires_in_hours: Annotated[int, Field(ge=1, le=720)] = 24
    token_budget: Annotated[int, Field(ge=100, le=32000)] = 4000
    evidence_mode: Literal["none", "id", "snippet"] = "none"
    requests_per_minute: Annotated[int, Field(ge=1, le=120)] = 30
    confirm_transfer: bool
    confirm_future_allow: bool = False


class GrantAuditInput(StrictModel):
    from_ts: str | None = Field(default=None, alias="from")
    to_ts: str | None = Field(default=None, alias="to")
    cursor: CursorStr | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 20


class PackPreviewOpInput(StrictModel):
    kinds: list[ExternalKind] = Field(
        default_factory=lambda: ["fact", "episode", "profile"]
    )
    format: Literal["markdown", "vault-memory/1"] = "vault-memory/1"
    token_budget: Annotated[int, Field(ge=100, le=32000)] = 4000
    evidence_mode: Literal["none", "id"] = "id"
    memory_ids: list[MemoryIdStr] | None = Field(default=None, max_length=1000)


class PackDraftOpInput(StrictModel):
    kinds: list[ExternalKind] = Field(
        default_factory=lambda: ["fact", "episode", "profile"]
    )
    format: Literal["markdown", "vault-memory/1"] = "vault-memory/1"
    token_budget: Annotated[int, Field(ge=100, le=32000)] = 4000
    evidence_mode: Literal["none", "id"] = "id"
    memory_ids: list[MemoryIdStr] = Field(min_length=1, max_length=1000)
    preview_sha256: Sha256Str
    preview_generated_at: str
    confirmed_ask_ids: list[MemoryIdStr] = Field(default_factory=list)
    confirm_evidence: bool
    confirm_unrecoverable_transfer: bool
    delivery_action: Literal["copy", "download"] = "download"


class MemorySearchInput(StrictModel):
    kinds: list[ExternalKind] | None = None
    query: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    limit: Annotated[int, Field(ge=1, le=50)] = 10
    cursor: CursorStr | None = None


class MemoryGetInput(StrictModel):
    kinds: list[ExternalKind] | None = None


class EvidenceGetInput(StrictModel):
    kinds: list[ExternalKind] | None = None


class ContextBuildInput(StrictModel):
    kinds: list[ExternalKind] | None = None
    query: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    token_budget: Annotated[int, Field(ge=100, le=32000)] | None = None
    format: Literal["vault-memory/1", "markdown"] = "vault-memory/1"
    evidence_mode: Literal["none", "id"] = "none"


def _parse(model_cls: type[Any], raw: dict[str, Any], request_id: str) -> Any:
    try:
        return model_cls.model_validate(raw)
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
            message="Grant or external-read input failed validation.",
            request_id=request_id,
            field_errors=field_errors,
        ) from exc


def _meter(
    *,
    request_id: str,
    attempt_id: str,
    metric: str,
    unit: str,
    quantity: int,
    measurement: Literal["actual", "estimated"] = "actual",
    suffix: str = "",
) -> dict[str, Any]:
    key = f"me_{request_id}_{metric}{('_' + suffix) if suffix else ''}"
    return {
        "meter_event_id": key[:128],
        "attempt_id": attempt_id,
        "metric": metric,
        "unit": unit,
        "quantity": str(max(0, int(quantity))),
        "measurement": measurement,
        "source": "vault",
        "observed_at": utc_now_rfc3339(),
    }


def _subject_dict_from_meta(meta: dict[str, Any]) -> dict[str, Any]:
    st = meta["subject_type"]
    if st == "app":
        return {
            "subject_type": "app",
            "app_id": meta["subject_app_id"],
            "subject_memo_did": meta["subject_memo_did"],
        }
    return {
        "subject_type": st,
        "subject_did": meta["subject_did"],
    }


def _load_grant_meta(tenant_store: VaultStore, grant_id: str) -> dict[str, Any] | None:
    ensure_grant_meta_schema(tenant_store)
    with tenant_store.connect() as db:
        row = db.execute(
            "SELECT * FROM gateway_grant_meta WHERE grant_id = ?", (grant_id,)
        ).fetchone()
    return dict(row) if row is not None else None


def _load_raw_grant(tenant_app: FastAPI, grant_id: str) -> dict[str, Any] | None:
    """按 grant_id 读取租户库中的原始授权记录（含 manifest 与实时状态）。"""
    repo = tenant_app.state.gateway_repository
    items, _ = repo.list_grant_page(bucket="all", limit=1000, offset=0)
    base = next((g for g in items if g["id"] == grant_id), None)
    if base is None:
        return None
    # 补充 manifest 与真实状态位（export_grants 列为 revoked / consumed / version / manifest_json）
    with tenant_app.state.vault_store.connect() as db:
        row = db.execute(
            "SELECT manifest_json, revoked, consumed, version FROM export_grants WHERE id = ?",
            (grant_id,),
        ).fetchone()
    if row is not None:
        base = dict(base)
        base["manifest"] = (
            json.loads(row["manifest_json"]) if row["manifest_json"] else None
        )
        base["revoked"] = bool(row["revoked"])
        base["consumed"] = bool(row["consumed"])
        base["version"] = int(row["version"])
    return base


def _format_grant(
    raw_grant: dict[str, Any],
    meta: dict[str, Any] | None,
    *,
    fallback_owner_did: str,
    fallback_space_id: str,
) -> dict[str, Any]:
    raw_status = str(raw_grant.get("status") or "active")
    if raw_grant.get("revoked") or raw_status == "revoked":
        status = "revoked"
    elif raw_grant.get("consumed") or raw_status == "consumed":
        status = "consumed"
    elif raw_status == "expired":
        status = "expired"
    else:
        status = "active"

    subject = (
        _subject_dict_from_meta(meta)
        if meta is not None
        else {"subject_type": "memo", "subject_did": fallback_owner_did}
    )
    gw_ops = [
        VAULT_TO_GATEWAY_OP.get(op, op) for op in (raw_grant.get("operations") or [])
    ]
    return {
        "grant_id": str(raw_grant["id"]),
        "grant_revision": int(meta["grant_revision"]) if meta else 1,
        "owner_memo_did": str(meta["owner_memo_did"]) if meta else fallback_owner_did,
        "space_id": str(meta["space_id"]) if meta else fallback_space_id,
        "subject": subject,
        "subject_label": str(
            (meta["subject_label"] if meta else None) or raw_grant.get("subject") or ""
        ),
        "purpose": str(
            (meta["purpose"] if meta else None) or raw_grant.get("purpose") or ""
        ),
        "mode": str(raw_grant.get("mode") or "live_scope"),
        "project_ids": [str(p) for p in (raw_grant.get("project_ids") or [])],
        "kinds": [str(k) for k in (raw_grant.get("kinds") or [])],
        "operations": gw_ops,
        "token_budget": int(raw_grant.get("token_budget") or 4000),
        "evidence_mode": str(raw_grant.get("evidence_mode") or "none"),
        "requests_per_minute": int(raw_grant.get("requests_per_minute") or 30),
        "status": status,
        "valid_until": str(raw_grant.get("expires_at") or ""),
        "pack_id": raw_grant.get("pack_id"),
        "created_at": str(raw_grant.get("created_at") or utc_now_rfc3339()),
    }


def _verify_grant_for_actor(
    *,
    tenant_app: FastAPI,
    claims: DelegationClaims,
    grant_id: str,
    required_gw_operation: str,
    requested_project_ids: list[str] | None,
    space: dict[str, Any] | None,
    request_id: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """核验 grant 存在性、有效状态、版本一致、主体匹配及项目范围。"""
    tenant_store: VaultStore = tenant_app.state.vault_store
    raw_grant = _load_raw_grant(tenant_app, grant_id)
    if raw_grant is None:
        raise GatewayContractError(
            status_code=403,
            code="GRANT_REVOKED",
            message="Memory grant does not exist or is no longer active.",
            request_id=request_id,
        )
    meta = _load_grant_meta(tenant_store, grant_id)

    # 状态校验
    if raw_grant.get("revoked") or raw_grant.get("status") == "revoked":
        raise GatewayContractError(
            status_code=403,
            code="GRANT_REVOKED",
            message="Memory grant has been revoked.",
            request_id=request_id,
        )
    if raw_grant.get("status") == "expired":
        raise GatewayContractError(
            status_code=403,
            code="GRANT_REVOKED",
            message="Memory grant has expired.",
            request_id=request_id,
        )
    if raw_grant.get("status") == "stale":
        raise GatewayContractError(
            status_code=409,
            code="PACK_APPROVAL_STALE",
            message="Approved pack grant is stale and requires re-approval.",
            request_id=request_id,
        )

    # 版本一致性校验
    if claims.grant_revision is not None and meta is not None:
        if int(meta["grant_revision"]) != int(claims.grant_revision):
            raise GatewayContractError(
                status_code=409,
                code="RESOURCE_VERSION_CONFLICT",
                message="Grant revision mismatch with delegation token.",
                request_id=request_id,
            )

    # 空间归属校验
    if space is not None and meta is not None and meta["space_id"] != space["space_id"]:
        raise GatewayContractError(
            status_code=403,
            code="PROJECT_SCOPE_DENIED",
            message="Grant does not belong to the requested space.",
            request_id=request_id,
        )

    # 结构化主体匹配校验（所有者本人始终具备访问权；Agent/App 必须精确匹配）
    if meta is not None and claims.actor_type != "service":
        st = meta["subject_type"]
        if claims.actor_type == "agent":
            if st != "agent" or meta["subject_did"] != claims.agent_did:
                raise GatewayContractError(
                    status_code=403,
                    code="PERMISSION_DENIED",
                    message="Grant subject does not match calling agent_did.",
                    request_id=request_id,
                )
        elif claims.actor_type == "app":
            if st == "app":
                if (
                    meta["subject_app_id"] != claims.app_id
                    or meta["subject_memo_did"] != claims.memo_did
                ):
                    raise GatewayContractError(
                        status_code=403,
                        code="PERMISSION_DENIED",
                        message="Grant subject does not match calling app delegation.",
                        request_id=request_id,
                    )
            elif meta["owner_memo_did"] != claims.memo_did:
                raise GatewayContractError(
                    status_code=403,
                    code="PERMISSION_DENIED",
                    message="App caller is not authorized for this grant.",
                    request_id=request_id,
                )
        elif claims.actor_type == "memo":
            if meta["owner_memo_did"] != claims.memo_did and not (
                st == "memo" and meta["subject_did"] == claims.memo_did
            ):
                raise GatewayContractError(
                    status_code=403,
                    code="PERMISSION_DENIED",
                    message="Calling MEMO DID is not authorized for this grant.",
                    request_id=request_id,
                )

    # 操作白名单校验
    vault_op = GATEWAY_TO_VAULT_OP[required_gw_operation]
    if vault_op not in set(raw_grant.get("operations") or []):
        raise GatewayContractError(
            status_code=403,
            code="PERMISSION_DENIED",
            message=f"Operation '{required_gw_operation}' is not permitted by this grant.",
            request_id=request_id,
        )

    # 项目范围校验
    if requested_project_ids is not None:
        grant_pids = set(raw_grant.get("project_ids") or [])
        if not set(requested_project_ids) <= grant_pids:
            raise GatewayContractError(
                status_code=403,
                code="PROJECT_SCOPE_DENIED",
                message="Requested project_ids exceed grant scope.",
                request_id=request_id,
            )

    return raw_grant, meta


# --- 1. 能力发现 & 授权管理（capability.list, grant.*） ---


def op_capability_list(
    tenant_app: FastAPI | None,
    *,
    service_version: str,
    capabilities_ops: list[dict[str, Any]],
    claims: DelegationClaims,
    space: dict[str, Any] | None,
    grant_id: str | None,
    request_id: str,
    attempt_id: str,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    grant_view: dict[str, Any] | None = None
    allowed_ops = [
        op
        for op in capabilities_ops
        if claims.actor_type in op.get("allowed_actor_types", [])
    ]
    if grant_id and tenant_app is not None:
        raw_grant = _load_raw_grant(tenant_app, grant_id)
        if (
            raw_grant is None
            or raw_grant.get("revoked")
            or raw_grant.get("status") != "active"
        ):
            raise GatewayContractError(
                status_code=403,
                code="GRANT_REVOKED",
                message="Grant is revoked or inactive.",
                request_id=request_id,
            )
        meta = _load_grant_meta(tenant_app.state.vault_store, grant_id)
        grant_view = _format_grant(
            raw_grant,
            meta,
            fallback_owner_did=(
                space["owner_memo_did"]
                if space
                else (claims.owner_memo_did or claims.memo_did or "")
            ),
            fallback_space_id=space["space_id"] if space else "",
        )
        permitted_set = set(grant_view["operations"])
        allowed_ops = [op for op in allowed_ops if op["operation_id"] in permitted_set]

    return (
        200,
        {
            "service_id": "vault",
            "service_version": service_version,
            "operations": allowed_ops,
            "grant": grant_view,
        },
        [
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="operation_completed_count",
                unit="call",
                quantity=1,
            )
        ],
    )


def op_grant_list(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any] | None,
    owner_memo_did: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    inp = _parse(GrantListInput, raw_input, request_id)
    tenant_store: VaultStore = tenant_app.state.vault_store
    ensure_grant_meta_schema(tenant_store)
    repo = tenant_app.state.gateway_repository
    raw_items, _ = repo.list_grant_page(bucket=inp.bucket, limit=500, offset=0)

    formatted: list[dict[str, Any]] = []
    for item in raw_items:
        meta = _load_grant_meta(tenant_store, item["id"])
        if (
            space is not None
            and meta is not None
            and meta["space_id"] != space["space_id"]
        ):
            continue
        formatted.append(
            _format_grant(
                item,
                meta,
                fallback_owner_did=owner_memo_did,
                fallback_space_id=space["space_id"] if space else "",
            )
        )

    items = formatted[: inp.limit]
    return (
        200,
        {"items": items, "next_cursor": None},
        [
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="operation_completed_count",
                unit="call",
                quantity=1,
            )
        ],
    )


async def op_grant_create(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_ids: list[str],
    draft_id: str | None,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    inp = _parse(GrantCreateInput, raw_input, request_id)
    if not project_ids or not set(project_ids) <= set(space["project_ids"]):
        raise GatewayContractError(
            status_code=403,
            code="PROJECT_SCOPE_DENIED",
            message="All grant project_ids must belong to the target space.",
            request_id=request_id,
        )

    # 校验并转换操作名
    vault_ops: list[str] = []
    for gw_op in inp.operations:
        mapped = GATEWAY_TO_VAULT_OP.get(gw_op)
        if mapped is None:
            raise GatewayContractError(
                status_code=422,
                code="INVALID_GRANT_SCOPE",
                message=f"Unsupported grant operation '{gw_op}'.",
                request_id=request_id,
            )
        vault_ops.append(mapped)

    if inp.mode == "live_scope":
        live_allowed = {"search_memory", "get_memory", "get_evidence", "build_context"}
        if not set(vault_ops) <= live_allowed:
            raise GatewayContractError(
                status_code=422,
                code="INVALID_GRANT_SCOPE",
                message="live_scope grants only allow memory.search, memory.get, evidence.get, context.build.",
                request_id=request_id,
            )
        if "get_evidence" in vault_ops and inp.evidence_mode != "snippet":
            raise GatewayContractError(
                status_code=422,
                code="INVALID_GRANT_SCOPE",
                message="evidence.get requires evidence_mode='snippet'.",
                request_id=request_id,
            )
    else:
        pack_allowed = {"get_pack_info", "read_memory_pack"}
        if not draft_id or not set(vault_ops) <= pack_allowed:
            raise GatewayContractError(
                status_code=422,
                code="INVALID_GRANT_SCOPE",
                message="approved_pack grants require draft_id and only allow pack.info / pack.deliver.",
                request_id=request_id,
            )

    if not inp.confirm_transfer or (
        inp.mode == "live_scope" and not inp.confirm_future_allow
    ):
        raise GatewayContractError(
            status_code=403,
            code="APPROVAL_REQUIRED",
            message="Owner transfer confirmation is required to create this grant.",
            request_id=request_id,
        )

    subject_obj = inp.subject
    if subject_obj.subject_type == "app":
        default_label = f"app:{subject_obj.app_id}"
    else:
        default_label = subject_obj.subject_did
    subject_label = (inp.subject_label or default_label)[:120]

    grant_cfg = GrantCreate(
        subject=subject_label,
        purpose=inp.purpose,
        mode=inp.mode,
        project_ids=project_ids,
        kinds=inp.kinds,
        operations=vault_ops,
        expires_in_hours=inp.expires_in_hours,
        token_budget=inp.token_budget,
        evidence_mode=inp.evidence_mode,
        requests_per_minute=inp.requests_per_minute,
        confirm_transfer=inp.confirm_transfer,
        confirm_future_allow=inp.confirm_future_allow,
    )

    try:
        created = await tenant_app.state.grant_service.create(
            grant_cfg,
            draft_id=draft_id,
            request_key=f"gw_{request_id}",
        )
    except DuplicateGrantError as exc:
        raise GatewayContractError(
            status_code=409,
            code="IDEMPOTENCY_CONFLICT",
            message=str(exc),
            request_id=request_id,
        ) from exc
    except GatewayError as exc:
        code = "PACK_APPROVAL_STALE" if exc.code == "PACK_APPROVAL_STALE" else exc.code
        raise GatewayContractError(
            status_code=exc.status_code,
            code=code,
            message=str(exc),
            request_id=request_id,
        ) from exc

    tenant_store: VaultStore = tenant_app.state.vault_store
    ensure_grant_meta_schema(tenant_store)
    now_iso = utc_now_rfc3339()
    with tenant_store.connect() as db:
        db.execute(
            """INSERT OR REPLACE INTO gateway_grant_meta
               (grant_id, grant_revision, owner_memo_did, space_id, subject_type,
                subject_did, subject_app_id, subject_memo_did, subject_label, purpose, updated_at)
               VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                created["id"],
                space["owner_memo_did"],
                space["space_id"],
                subject_obj.subject_type,
                subject_obj.subject_did if subject_obj.subject_type != "app" else None,
                subject_obj.app_id if subject_obj.subject_type == "app" else None,
                subject_obj.subject_memo_did
                if subject_obj.subject_type == "app"
                else None,
                subject_label,
                inp.purpose,
                now_iso,
            ),
        )
    meta = _load_grant_meta(tenant_store, created["id"])
    raw_grant = _load_raw_grant(tenant_app, created["id"]) or created
    result = _format_grant(
        raw_grant,
        meta,
        fallback_owner_did=space["owner_memo_did"],
        fallback_space_id=space["space_id"],
    )
    return (
        201,
        result,
        [
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="operation_completed_count",
                unit="call",
                quantity=1,
            )
        ],
    )


def op_grant_revoke(
    tenant_app: FastAPI,
    root_gw_store: GatewayIntegrationStore,
    *,
    space: dict[str, Any] | None,
    grant_id: str,
    expected_revision: int | None,
    owner_memo_did: str,
    request_id: str,
    attempt_id: str,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    tenant_store: VaultStore = tenant_app.state.vault_store
    ensure_grant_meta_schema(tenant_store)
    raw_grant = _load_raw_grant(tenant_app, grant_id)
    if raw_grant is None:
        raise GatewayContractError(
            status_code=404,
            code="GRANT_NOT_FOUND",
            message="Memory grant not found.",
            request_id=request_id,
        )
    meta = _load_grant_meta(tenant_store, grant_id)
    current_rev = int(meta["grant_revision"]) if meta else 1
    if expected_revision is not None and expected_revision != current_rev:
        raise GatewayContractError(
            status_code=409,
            code="GRANT_REVISION_CONFLICT",
            message="grant_revision does not match current version.",
            request_id=request_id,
        )

    tenant_app.state.gateway_repository.revoke(grant_id)
    new_rev = current_rev + 1
    now_iso = utc_now_rfc3339()
    resolved_space_id = (
        str(meta["space_id"]) if meta else (space["space_id"] if space else "")
    )
    resolved_owner = str(meta["owner_memo_did"]) if meta else owner_memo_did
    with tenant_store.connect() as db:
        if meta is not None:
            db.execute(
                """UPDATE gateway_grant_meta
                   SET grant_revision = ?, updated_at = ?
                   WHERE grant_id = ?""",
                (new_rev, now_iso, grant_id),
            )
        else:
            db.execute(
                """INSERT INTO gateway_grant_meta
                   (grant_id, grant_revision, owner_memo_did, space_id, subject_type,
                    subject_did, subject_label, purpose, updated_at)
                   VALUES (?, ?, ?, ?, 'memo', ?, ?, ?, ?)""",
                (
                    grant_id,
                    new_rev,
                    resolved_owner,
                    resolved_space_id,
                    resolved_owner,
                    str(raw_grant.get("subject") or ""),
                    str(raw_grant.get("purpose") or ""),
                    now_iso,
                ),
            )

    # 写入持久化 Outbox 事件 grant.changed，通知 Gateway 同步撤销后续执行与交付（T03）
    root_gw_store.enqueue_outbox_event(
        request_id=request_id,
        event_type="grant.changed",
        payload={
            "owner_memo_did": resolved_owner,
            "grant_id": grant_id,
            "grant_revision": new_rev,
            "status": "revoked",
            "space_id": resolved_space_id,
            "project_ids": [str(p) for p in (raw_grant.get("project_ids") or [])],
        },
    )

    updated_raw = _load_raw_grant(tenant_app, grant_id) or (
        raw_grant | {"status": "revoked"}
    )
    updated_meta = _load_grant_meta(tenant_store, grant_id)
    return (
        200,
        _format_grant(
            updated_raw,
            updated_meta,
            fallback_owner_did=resolved_owner,
            fallback_space_id=resolved_space_id,
        ),
        [
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="operation_completed_count",
                unit="call",
                quantity=1,
            )
        ],
    )


def op_grant_audit(
    tenant_app: FastAPI,
    *,
    grant_id: str,
    owner_memo_did: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    inp = _parse(GrantAuditInput, raw_input, request_id)
    raw_grant = _load_raw_grant(tenant_app, grant_id)
    if raw_grant is None:
        raise GatewayContractError(
            status_code=404,
            code="GRANT_NOT_FOUND",
            message="Memory grant not found.",
            request_id=request_id,
        )
    meta = _load_grant_meta(tenant_app.state.vault_store, grant_id)
    rev = int(meta["grant_revision"]) if meta else 1
    raw_events = tenant_app.state.gateway_repository.audit(grant_id)
    items: list[dict[str, Any]] = []
    for idx, ev in enumerate(raw_events[: inp.limit]):
        items.append(
            {
                "event_id": str(ev.get("request_id") or f"ga_{grant_id}_{idx}"),
                "grant_id": grant_id,
                "grant_revision": rev,
                "request_id": None,
                "operation_id": VAULT_TO_GATEWAY_OP.get(
                    str(ev.get("operation") or ""), str(ev.get("operation") or "")
                ),
                "status": str(ev.get("decision") or ev.get("status") or "recorded"),
                "actor_memo_did": owner_memo_did,
                "agent_did": meta["subject_did"]
                if (meta and meta["subject_type"] == "agent")
                else None,
                "occurred_at": str(ev.get("created_at") or utc_now_rfc3339()),
                "reason_code": ev.get("reason"),
            }
        )
    return (
        200,
        {"items": items, "next_cursor": None},
        [
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="operation_completed_count",
                unit="call",
                quantity=1,
            )
        ],
    )


# --- 2. 固定记忆包预览与草稿（pack.preview, pack.draft） ---


async def op_pack_preview(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_ids: list[str],
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    inp = _parse(PackPreviewOpInput, raw_input, request_id)
    if not project_ids or not set(project_ids) <= set(space["project_ids"]):
        raise GatewayContractError(
            status_code=403,
            code="PROJECT_SCOPE_DENIED",
            message="Requested project_ids exceed space scope.",
            request_id=request_id,
        )
    service = tenant_app.state.gateway_service
    try:
        sources = await service.load_sources(project_ids)
        preview_req = PackPreviewRequest(
            namespaces=project_ids,
            kinds=inp.kinds,
            format=inp.format,
            token_budget=inp.token_budget,
            evidence_mode=inp.evidence_mode,
            memory_ids=inp.memory_ids,
        )
        data = MemoryPackService().preview(preview_req, to_pack_sources(sources))
    except (GatewayError, MemoryPackError) as exc:
        raise GatewayContractError(
            status_code=exc.status_code,
            code=exc.code,
            message=str(exc),
            request_id=request_id,
        ) from exc

    dumped = data.model_dump()
    return (
        200,
        dumped,
        [
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="operation_completed_count",
                unit="call",
                quantity=1,
            ),
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="estimated_context_tokens",
                unit="token",
                quantity=int(data.estimated_tokens),
                measurement="estimated",
            ),
        ],
    )


async def op_pack_draft(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_ids: list[str],
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    inp = _parse(PackDraftOpInput, raw_input, request_id)
    if not project_ids or not set(project_ids) <= set(space["project_ids"]):
        raise GatewayContractError(
            status_code=403,
            code="PROJECT_SCOPE_DENIED",
            message="Requested project_ids exceed space scope.",
            request_id=request_id,
        )
    if not inp.confirm_unrecoverable_transfer:
        raise GatewayContractError(
            status_code=403,
            code="APPROVAL_REQUIRED",
            message="confirm_unrecoverable_transfer must be true.",
            request_id=request_id,
        )
    service = tenant_app.state.gateway_service
    repo = tenant_app.state.gateway_repository
    try:
        export_req = PackExportRequest(
            namespaces=project_ids,
            kinds=inp.kinds,
            format=inp.format,
            token_budget=inp.token_budget,
            evidence_mode=inp.evidence_mode,
            memory_ids=inp.memory_ids,
            preview_sha256=inp.preview_sha256,
            preview_generated_at=inp.preview_generated_at,
            confirmed_ask_ids=inp.confirmed_ask_ids,
            confirm_evidence=inp.confirm_evidence,
            confirm_unrecoverable_transfer=inp.confirm_unrecoverable_transfer,
            delivery_action=inp.delivery_action,
        )
        sources = await service.load_sources(project_ids)
        exported = MemoryPackService().export(export_req, to_pack_sources(sources))
        selected = [s for s in sources if s.memory_id in exported.included_ids]
        cfg = {
            "format": inp.format,
            "evidence_mode": inp.evidence_mode,
            "token_budget": inp.token_budget,
        }
        manifest = service.manifest(selected, cfg, exported.generated_at)
        estimated_tokens = int(
            manifest.get("estimated_tokens", exported.estimated_tokens)
        )
        draft_id = repo.save_draft(
            manifest,
            {
                "project_ids": sorted(set(project_ids)),
                "kinds": sorted(set(inp.kinds)),
                "included_count": exported.included_count,
                "estimated_tokens": estimated_tokens,
            },
        )
        draft_row = repo.draft(draft_id)
    except (GatewayError, MemoryPackError, RepositoryDeniedError) as exc:
        code = getattr(exc, "code", "PACK_APPROVAL_STALE")
        status_code = getattr(exc, "status_code", 409)
        raise GatewayContractError(
            status_code=status_code,
            code=code,
            message=str(exc),
            request_id=request_id,
        ) from exc

    return (
        201,
        {
            "draft_id": draft_id,
            "project_ids": sorted(set(project_ids)),
            "included_count": exported.included_count,
            "content_sha256": exported.content_sha256,
            "estimated_tokens": estimated_tokens,
            "estimate_is_approximate": True,
            "valid_until": str(draft_row.get("expires_at") or exported.generated_at),
        },
        [
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="operation_completed_count",
                unit="call",
                quantity=1,
            ),
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="estimated_context_tokens",
                unit="token",
                quantity=estimated_tokens,
                measurement="estimated",
            ),
        ],
    )


# --- 3. Agent 委托读取与固定记忆包交付（memory.search/get, evidence.get, context.build, pack.info/deliver） ---


async def op_memory_search(
    tenant_app: FastAPI,
    *,
    claims: DelegationClaims,
    space: dict[str, Any],
    grant_id: str,
    project_ids: list[str],
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    inp = _parse(MemorySearchInput, raw_input, request_id)
    raw_grant, _ = _verify_grant_for_actor(
        tenant_app=tenant_app,
        claims=claims,
        grant_id=grant_id,
        required_gw_operation="memory.search",
        requested_project_ids=project_ids,
        space=space,
        request_id=request_id,
    )
    body = {
        "project_ids": project_ids,
        "kinds": inp.kinds,
        "query": inp.query,
        "limit": inp.limit,
        "cursor": inp.cursor,
    }
    try:
        result, used, _ = await tenant_app.state.gateway_service._execute(
            raw_grant, "search_memory", body
        )
    except GatewayError as exc:
        raise GatewayContractError(
            status_code=exc.status_code,
            code=exc.code,
            message=str(exc),
            request_id=request_id,
        ) from exc

    return (
        200,
        result,
        [
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="search_count",
                unit="call",
                quantity=1,
            ),
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="returned_memory_count",
                unit="item",
                quantity=len(used),
            ),
        ],
    )


async def op_memory_get(
    tenant_app: FastAPI,
    *,
    claims: DelegationClaims,
    space: dict[str, Any],
    grant_id: str,
    project_ids: list[str],
    memory_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    inp = _parse(MemoryGetInput, raw_input, request_id)
    raw_grant, _ = _verify_grant_for_actor(
        tenant_app=tenant_app,
        claims=claims,
        grant_id=grant_id,
        required_gw_operation="memory.get",
        requested_project_ids=project_ids,
        space=space,
        request_id=request_id,
    )
    try:
        result, _, _ = await tenant_app.state.gateway_service._execute(
            raw_grant,
            "get_memory",
            {"project_ids": project_ids, "kinds": inp.kinds, "memory_id": memory_id},
        )
    except GatewayError as exc:
        raise GatewayContractError(
            status_code=404 if exc.code == "ACCESS_DENIED" else exc.status_code,
            code="MEMORY_UNAVAILABLE" if exc.code == "ACCESS_DENIED" else exc.code,
            message=str(exc),
            request_id=request_id,
        ) from exc

    return (
        200,
        result,
        [
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="memory_read_count",
                unit="call",
                quantity=1,
            ),
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="returned_memory_count",
                unit="item",
                quantity=1,
            ),
        ],
    )


async def op_evidence_get(
    tenant_app: FastAPI,
    *,
    claims: DelegationClaims,
    space: dict[str, Any],
    grant_id: str,
    project_ids: list[str],
    memory_id: str,
    evidence_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    inp = _parse(EvidenceGetInput, raw_input, request_id)
    raw_grant, _ = _verify_grant_for_actor(
        tenant_app=tenant_app,
        claims=claims,
        grant_id=grant_id,
        required_gw_operation="evidence.get",
        requested_project_ids=project_ids,
        space=space,
        request_id=request_id,
    )
    if raw_grant.get("evidence_mode") != "snippet":
        raise GatewayContractError(
            status_code=403,
            code="EVIDENCE_SCOPE_DENIED",
            message="Grant evidence_mode does not permit snippet access.",
            request_id=request_id,
        )
    try:
        result, _, _ = await tenant_app.state.gateway_service._execute(
            raw_grant,
            "get_evidence",
            {
                "project_ids": project_ids,
                "kinds": inp.kinds,
                "memory_id": memory_id,
                "evidence_id": evidence_id,
            },
        )
    except GatewayError as exc:
        raise GatewayContractError(
            status_code=404 if exc.code == "ACCESS_DENIED" else exc.status_code,
            code="EVIDENCE_UNAVAILABLE" if exc.code == "ACCESS_DENIED" else exc.code,
            message=str(exc),
            request_id=request_id,
        ) from exc

    return (
        200,
        result,
        [
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="evidence_read_count",
                unit="call",
                quantity=1,
            ),
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="returned_evidence_count",
                unit="item",
                quantity=1,
            ),
        ],
    )


async def op_context_build(
    tenant_app: FastAPI,
    *,
    claims: DelegationClaims,
    space: dict[str, Any],
    grant_id: str,
    project_ids: list[str],
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    inp = _parse(ContextBuildInput, raw_input, request_id)
    raw_grant, _ = _verify_grant_for_actor(
        tenant_app=tenant_app,
        claims=claims,
        grant_id=grant_id,
        required_gw_operation="context.build",
        requested_project_ids=project_ids,
        space=space,
        request_id=request_id,
    )
    grant_budget = int(raw_grant.get("token_budget") or 4000)
    req_budget = (
        inp.token_budget if inp.token_budget is not None else min(4000, grant_budget)
    )
    if req_budget > grant_budget:
        raise GatewayContractError(
            status_code=403,
            code="TOKEN_BUDGET_EXCEEDED",
            message="Requested token_budget exceeds grant token_budget.",
            request_id=request_id,
        )
    try:
        result, used, _ = await tenant_app.state.gateway_service._execute(
            raw_grant,
            "build_context",
            {
                "project_ids": project_ids,
                "kinds": inp.kinds,
                "query": inp.query,
                "token_budget": req_budget,
                "format": inp.format,
                "evidence_mode": inp.evidence_mode,
            },
        )
    except GatewayError as exc:
        raise GatewayContractError(
            status_code=exc.status_code,
            code=exc.code,
            message=str(exc),
            request_id=request_id,
        ) from exc

    result_with_format = {"format": inp.format, **result}
    return (
        200,
        result_with_format,
        [
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="context_build_count",
                unit="call",
                quantity=1,
            ),
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="returned_memory_count",
                unit="item",
                quantity=len(used),
            ),
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="estimated_context_tokens",
                unit="token",
                quantity=int(result.get("estimated_tokens") or 0),
                measurement="estimated",
            ),
        ],
    )


async def op_pack_info(
    tenant_app: FastAPI,
    *,
    claims: DelegationClaims,
    space: dict[str, Any] | None,
    grant_id: str,
    pack_id: str,
    request_id: str,
    attempt_id: str,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    raw_grant, _ = _verify_grant_for_actor(
        tenant_app=tenant_app,
        claims=claims,
        grant_id=grant_id,
        required_gw_operation="pack.info",
        requested_project_ids=None,
        space=space,
        request_id=request_id,
    )
    if raw_grant.get("pack_id") != pack_id:
        raise GatewayContractError(
            status_code=404,
            code="PACK_NOT_FOUND",
            message="Pack does not match this grant.",
            request_id=request_id,
        )
    try:
        result, _, _ = await tenant_app.state.gateway_service._execute(
            raw_grant, "get_pack_info", {"pack_id": pack_id}
        )
    except GatewayError as exc:
        raise GatewayContractError(
            status_code=exc.status_code,
            code=exc.code,
            message=str(exc),
            request_id=request_id,
        ) from exc

    tenant_store: VaultStore = tenant_app.state.vault_store
    ensure_grant_meta_schema(tenant_store)
    with tenant_store.connect() as db:
        delivered = db.execute(
            "SELECT 1 FROM vault_pack_deliveries WHERE pack_id = ?", (pack_id,)
        ).fetchone()
    return (
        200,
        {
            "pack_id": pack_id,
            "grant_id": grant_id,
            "included_count": int(result.get("included_count") or 0),
            "estimated_tokens": int(result.get("estimated_tokens") or 0),
            "estimate_is_approximate": True,
            "content_sha256": str(result.get("content_sha256") or ""),
            "format": str(result.get("format") or "vault-memory/1"),
            "consumed": bool(raw_grant.get("consumed") or delivered is not None),
            "valid_until": str(raw_grant.get("expires_at") or ""),
        },
        [
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="operation_completed_count",
                unit="call",
                quantity=1,
            )
        ],
    )


async def op_pack_deliver(
    tenant_app: FastAPI,
    *,
    claims: DelegationClaims,
    space: dict[str, Any] | None,
    grant_id: str,
    pack_id: str,
    request_id: str,
    attempt_id: str,
) -> tuple[int, dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """唯一受权交付固定记忆包；持久化 delivery_id 支持同请求断线恢复（T08），拒绝二次消费（409）。"""
    raw_grant, _ = _verify_grant_for_actor(
        tenant_app=tenant_app,
        claims=claims,
        grant_id=grant_id,
        required_gw_operation="pack.deliver",
        requested_project_ids=None,
        space=space,
        request_id=request_id,
    )
    if raw_grant.get("pack_id") != pack_id:
        raise GatewayContractError(
            status_code=404,
            code="PACK_NOT_FOUND",
            message="Pack does not match this grant.",
            request_id=request_id,
        )

    tenant_store: VaultStore = tenant_app.state.vault_store
    ensure_grant_meta_schema(tenant_store)

    # 检查是否已消费过（支持同 request_id 恢复，拒绝不同 request_id 二次消费）
    with tenant_store.connect() as db:
        existing = db.execute(
            "SELECT * FROM vault_pack_deliveries WHERE pack_id = ?", (pack_id,)
        ).fetchone()
    if existing is not None:
        if str(existing["request_id"]) != request_id:
            raise GatewayContractError(
                status_code=409,
                code="PACK_ALREADY_USED",
                message="Approved memory pack has already been delivered.",
                request_id=request_id,
            )
        info = json.loads(str(existing["pack_info_json"]))
        delivery_blob = {
            "delivery_id": str(existing["delivery_id"]),
            "media_type": str(existing["media_type"]),
            "content_sha256": str(existing["content_sha256"]),
            "byte_length": str(existing["byte_length"]),
            "bytes": str(existing["rendered_content"]).encode("utf-8"),
        }
        return (
            200,
            {
                **info,
                "consumed": True,
                "delivery_id": str(existing["delivery_id"]),
                "media_type": str(existing["media_type"]),
                "byte_length": str(existing["byte_length"]),
                "result_url": f"/v1/gateway/calls/{request_id}/result",
            },
            [
                _meter(
                    request_id=request_id,
                    attempt_id=attempt_id,
                    metric="pack_delivery_count",
                    unit="delivery",
                    quantity=1,
                )
            ],
            delivery_blob,
        )

    try:
        result, _, raw_content = await tenant_app.state.gateway_service._execute(
            raw_grant, "read_memory_pack", {"pack_id": pack_id}
        )
    except GatewayError as exc:
        if exc.code == "PACK_APPROVAL_STALE":
            tenant_app.state.gateway_repository.mark_stale(grant_id)
        raise GatewayContractError(
            status_code=exc.status_code,
            code=exc.code,
            message=str(exc),
            request_id=request_id,
        ) from exc

    rendered_str = (
        raw_content
        if raw_content is not None
        else json.dumps(result, ensure_ascii=False)
    )
    rendered_bytes = rendered_str.encode("utf-8")
    fmt = str(result.get("format") or "vault-memory/1")
    media_type = (
        "text/markdown; charset=utf-8" if fmt == "markdown" else "application/json"
    )
    content_hash = sha256_hex(rendered_bytes)
    byte_length = str(len(rendered_bytes))
    delivery_id = f"vd_pack_{uuid.uuid4().hex[:14]}"
    now_iso = utc_now_rfc3339()

    pack_info = {
        "pack_id": pack_id,
        "grant_id": grant_id,
        "included_count": int(result.get("included_count") or 0),
        "estimated_tokens": int(result.get("estimated_tokens") or 0),
        "estimate_is_approximate": True,
        "content_sha256": content_hash,
        "format": fmt,
        "consumed": True,
        "valid_until": str(raw_grant.get("expires_at") or ""),
    }

    with tenant_store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO vault_pack_deliveries
               (pack_id, grant_id, request_id, delivery_id, media_type, content_sha256,
                byte_length, rendered_content, pack_info_json, consumed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                pack_id,
                grant_id,
                request_id,
                delivery_id,
                media_type,
                content_hash,
                byte_length,
                rendered_str,
                json.dumps(pack_info, ensure_ascii=False, separators=(",", ":")),
                now_iso,
            ),
        )
        db.execute(
            "UPDATE export_grants SET consumed = 1 WHERE id = ? AND consumed = 0",
            (grant_id,),
        )

    delivery_blob = {
        "delivery_id": delivery_id,
        "media_type": media_type,
        "content_sha256": content_hash,
        "byte_length": byte_length,
        "bytes": rendered_bytes,
    }
    return (
        200,
        {
            **pack_info,
            "delivery_id": delivery_id,
            "media_type": media_type,
            "byte_length": byte_length,
            "result_url": f"/v1/gateway/calls/{request_id}/result",
        },
        [
            _meter(
                request_id=request_id,
                attempt_id=attempt_id,
                metric="pack_delivery_count",
                unit="delivery",
                quantity=1,
            )
        ],
        delivery_blob,
    )
