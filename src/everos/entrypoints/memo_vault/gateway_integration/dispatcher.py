"""Gateway operation_id 能力目录、权限预检（/authorize）与业务执行分发器（/requests）。"""

from __future__ import annotations

import base64
import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI
from pydantic import ValidationError

from ..storage import VaultStore
from ..tenancy import manager as tenant_manager
from ..gateway_runtime import configure_gateway
from .canonical import (
    canonical_json_bytes,
    canonical_sha256,
    sha256_hex,
    utc_now_rfc3339,
)
from .config import GatewayIntegrationConfig
from .gateway_client import GatewayServiceClient
from .ops_account_link import (
    op_account_link_confirm,
    op_account_link_discover,
    op_account_link_preview,
    op_account_link_status,
    op_account_link_unlink,
    resolve_or_sync_unified_link,
)
from .ops_artifacts import (
    op_artifact_describe,
    op_artifact_download,
    op_artifact_link_data_did,
    op_artifact_list,
)
from .ops_capture import (
    op_capture_conversation,
    op_capture_extract,
    op_capture_list,
    op_capture_status,
    op_capture_web,
)
from .ops_chat import (
    op_chat_attachment,
    op_chat_cancel,
    op_chat_create,
    op_chat_delete,
    op_chat_detail,
    op_chat_list,
    op_chat_message,
    op_chat_update,
)
from .ops_grants_external import (
    _load_raw_grant,
    op_capability_list,
    op_context_build,
    op_evidence_get,
    op_grant_audit,
    op_grant_create,
    op_grant_list,
    op_grant_revoke,
    op_memory_get,
    op_memory_search,
    op_pack_deliver,
    op_pack_draft,
    op_pack_info,
    op_pack_preview,
)
from .ops_imports_jobs import (
    op_import_create,
    op_import_preview,
    op_job_cancel,
    op_job_retry,
    op_job_status,
)
from .ops_memories import (
    op_candidate_confirm,
    op_candidate_list,
    op_candidate_reject,
    op_memory_delete,
    op_memory_detail,
    op_memory_list,
    op_memory_update,
    op_memory_withdraw,
)
from .ops_settlement import op_settlement_record
from .ops_spaces_extra import (
    assert_agent_space_access,
    rebind_or_unlink_space_agent,
)
from .schemas import (
    AuthorizationDecision,
    AuthorizationRequest,
    DelegationClaims,
    ExecuteRequest,
    ExecutionErrorDetail,
    ExecutionResponse,
    ExecutionView,
    ExecutionViewError,
    GatewayContractError,
    MeterEvent,
    OperationCapability,
    OperationLimits,
    OperationMeterSpec,
    PricingSuggestion,
    ProductDelivery,
    ProjectCreateInput,
    ProjectListInput,
    QuoteBasis,
    QuoteQuantity,
    ResourceRefs,
    ServiceCapabilities,
    SpaceEnsureInput,
    SpaceListInput,
    SpaceUpdateInput,
    VaultReceipt,
)
from .store import GatewayIntegrationStore


def _public_space(space: dict[str, Any]) -> dict[str, Any]:
    return {
        "space_id": space["space_id"],
        "owner_memo_did": space["owner_memo_did"],
        "client_space_key": space["client_space_key"],
        "platform": space["platform"],
        "display_name": space["display_name"],
        "description": space["description"],
        "agent_did": space["agent_did"],
        "project_ids": list(space["project_ids"]),
        "revision": space["revision"],
        "status": space["status"],
        "created_at": space["created_at"],
        "updated_at": space["updated_at"],
    }


def _encode_cursor(offset: int, binding: str) -> str:
    raw = json.dumps({"o": offset, "b": binding}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str | None, binding: str, request_id: str) -> int:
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


def _cap(
    operation_id: str,
    *,
    modes: list[Any] | None = None,
    protocols: list[Any] | None = None,
    actors: list[Any] | None = None,
    requires_grant: bool = False,
    requires_project: bool = True,
    meters: list[OperationMeterSpec] | None = None,
    pricing: PricingSuggestion | None = None,
    max_req_bytes: str = "4194304",
    max_res_bytes: str = "33554432",
) -> OperationCapability:
    op_slug = operation_id.replace(".", "_")
    return OperationCapability(
        operation_id=operation_id,
        input_schema_id=f"vault.{op_slug}.input.v1",
        result_schema_id=f"vault.{op_slug}.result.v1",
        enabled=True,
        modes=modes or ["sync"],
        protocols=protocols or ["http"],
        allowed_actor_types=actors or ["memo", "app"],
        requires_product_grant=requires_grant,
        requires_project_scope=requires_project,
        limits=OperationLimits(
            max_request_bytes=max_req_bytes,
            max_result_bytes=max_res_bytes,
            max_projects=32,
            requests_per_minute=120,
        ),
        meters=meters
        or [
            OperationMeterSpec(
                metric="operation_completed_count", unit="call", measurement="actual"
            )
        ],
        pricing_suggestion=pricing or PricingSuggestion(mode="free"),
    )


def build_capabilities(config: GatewayIntegrationConfig) -> ServiceCapabilities:
    """生成符合契约 4.2 的全量已实现 Vault 服务能力目录（共 53 个 operation_id）。"""
    m_op = OperationMeterSpec(
        metric="operation_completed_count", unit="call", measurement="actual"
    )
    m_ret = OperationMeterSpec(
        metric="returned_memory_count", unit="item", measurement="actual"
    )
    m_created = OperationMeterSpec(
        metric="created_memory_count", unit="item", measurement="actual"
    )
    m_est = OperationMeterSpec(
        metric="estimated_context_tokens", unit="token", measurement="estimated"
    )

    operations = [
        # 空间与项目（5）
        _cap("space.list", actors=["memo", "agent", "app"], requires_project=False),
        _cap("space.ensure", actors=["memo", "app"], requires_project=False),
        _cap("space.update", actors=["memo", "app"], requires_project=False),
        _cap("project.list", actors=["memo", "agent", "app"]),
        _cap("project.create", actors=["memo", "app"]),
        # 本人记忆管理（5）
        _cap("memory.list", meters=[m_op, m_ret]),
        _cap("memory.detail", meters=[m_op, m_ret]),
        _cap("memory.update"),
        _cap("memory.delete"),
        _cap("memory.withdraw"),
        # 候选审核（3）
        _cap("candidate.list"),
        _cap("candidate.confirm", modes=["sync", "async"], meters=[m_op, m_created]),
        _cap("candidate.reject"),
        # 原始资料与 Data DID（4）
        _cap("artifact.list", actors=["memo", "agent", "app"]),
        _cap("artifact.describe", actors=["memo", "agent", "app"]),
        _cap("artifact.download", actors=["memo", "agent", "app"]),
        _cap("artifact.link_data_did", actors=["service"]),
        # MEMO Plugins 采集（5）
        _cap(
            "capture.web",
            actors=["memo", "app"],
            meters=[
                OperationMeterSpec(
                    metric="accepted_record_count", unit="record", measurement="actual"
                ),
                OperationMeterSpec(
                    metric="ingested_bytes", unit="byte", measurement="actual"
                ),
            ],
            max_req_bytes="16777216",
        ),
        _cap(
            "capture.conversation",
            actors=["memo", "app"],
            meters=[
                OperationMeterSpec(
                    metric="accepted_record_count", unit="record", measurement="actual"
                ),
                OperationMeterSpec(
                    metric="ingested_bytes", unit="byte", measurement="actual"
                ),
                OperationMeterSpec(
                    metric="document_count", unit="document", measurement="actual"
                ),
            ],
            max_req_bytes="16777216",
        ),
        _cap("capture.list", actors=["memo", "app"], requires_project=False),
        _cap("capture.status", actors=["memo", "app"], requires_project=False),
        _cap(
            "capture.extract",
            modes=["async"],
            actors=["memo", "app"],
            requires_project=False,
            meters=[
                OperationMeterSpec(
                    metric="processed_document_count",
                    unit="document",
                    measurement="actual",
                ),
                OperationMeterSpec(
                    metric="task_completed_count", unit="task", measurement="actual"
                ),
            ],
        ),
        # 能力与授权（5）
        _cap(
            "capability.list", actors=["memo", "agent", "app"], requires_project=False
        ),
        _cap("grant.list", requires_project=False),
        _cap("grant.create"),
        _cap("grant.revoke", requires_project=False),
        _cap("grant.audit", requires_project=False),
        # 记忆包与外部委托读取 / MCP（8）
        _cap("pack.preview", meters=[m_op, m_est]),
        _cap("pack.draft", meters=[m_op, m_est]),
        _cap(
            "pack.info",
            protocols=["http", "mcp"],
            actors=["memo", "agent", "app"],
            requires_grant=True,
            requires_project=False,
        ),
        _cap(
            "pack.deliver",
            protocols=["http", "mcp"],
            actors=["memo", "agent", "app"],
            requires_grant=True,
            requires_project=False,
            meters=[
                OperationMeterSpec(
                    metric="pack_delivery_count", unit="delivery", measurement="actual"
                )
            ],
            pricing=PricingSuggestion(
                mode="fixed", metric="pack_delivery_count", unit="delivery"
            ),
        ),
        _cap(
            "memory.search",
            protocols=["http", "mcp"],
            actors=["memo", "agent", "app"],
            requires_grant=True,
            meters=[
                OperationMeterSpec(
                    metric="search_count", unit="call", measurement="actual"
                ),
                m_ret,
            ],
            pricing=PricingSuggestion(
                mode="per_call", metric="search_count", unit="call"
            ),
        ),
        _cap(
            "memory.get",
            protocols=["http", "mcp"],
            actors=["memo", "agent", "app"],
            requires_grant=True,
            meters=[
                OperationMeterSpec(
                    metric="memory_read_count", unit="call", measurement="actual"
                ),
                m_ret,
            ],
            pricing=PricingSuggestion(
                mode="per_call", metric="memory_read_count", unit="call"
            ),
        ),
        _cap(
            "evidence.get",
            protocols=["http", "mcp"],
            actors=["memo", "agent", "app"],
            requires_grant=True,
            meters=[
                OperationMeterSpec(
                    metric="evidence_read_count", unit="call", measurement="actual"
                ),
                OperationMeterSpec(
                    metric="returned_evidence_count", unit="item", measurement="actual"
                ),
            ],
            pricing=PricingSuggestion(
                mode="per_call", metric="evidence_read_count", unit="call"
            ),
        ),
        _cap(
            "context.build",
            protocols=["http", "mcp"],
            actors=["memo", "agent", "app"],
            requires_grant=True,
            meters=[
                OperationMeterSpec(
                    metric="context_build_count", unit="call", measurement="actual"
                ),
                m_ret,
                m_est,
            ],
            pricing=PricingSuggestion(
                mode="per_call", metric="context_build_count", unit="call"
            ),
        ),
        # 文件导入与异步任务控制（5）
        _cap("import.preview", actors=["memo", "app"]),
        _cap(
            "import.create",
            modes=["async"],
            actors=["memo", "app"],
            meters=[
                OperationMeterSpec(
                    metric="accepted_record_count", unit="record", measurement="actual"
                ),
                OperationMeterSpec(
                    metric="ingested_bytes", unit="byte", measurement="actual"
                ),
                OperationMeterSpec(
                    metric="document_count", unit="document", measurement="actual"
                ),
            ],
            max_req_bytes="104857600",
        ),
        _cap("job.status", actors=["memo", "app"], requires_project=False),
        _cap(
            "job.retry",
            modes=["sync", "async"],
            actors=["memo", "app"],
            requires_project=False,
        ),
        _cap("job.cancel", actors=["memo", "app"], requires_project=False),
        # Agent Chat（8）
        _cap("chat.list", actors=["memo", "app"], requires_project=False),
        _cap("chat.create", actors=["memo", "app"]),
        _cap("chat.detail", actors=["memo", "app"], requires_project=False),
        _cap("chat.update", actors=["memo", "app"], requires_project=False),
        _cap("chat.delete", actors=["memo", "app"], requires_project=False),
        _cap(
            "chat.attachment",
            actors=["memo", "app"],
            meters=[
                m_op,
                OperationMeterSpec(
                    metric="ingested_bytes", unit="byte", measurement="actual"
                ),
            ],
            max_req_bytes="16777216",
        ),
        _cap(
            "chat.message",
            modes=["async", "stream"],
            actors=["memo", "app"],
            requires_project=False,
        ),
        _cap("chat.cancel", actors=["memo", "app"], requires_project=False),
        # P1 结算回写（1）
        _cap("settlement.record", actors=["service"], requires_project=False),
        # 历史账号显式确认关联与安全发现（5）
        _cap("account.link.discover", actors=["memo", "app"], requires_project=False),
        _cap("account.link.preview", actors=["memo", "app"], requires_project=False),
        _cap("account.link.confirm", actors=["memo", "app"], requires_project=False),
        _cap("account.link.unlink", actors=["memo", "app"], requires_project=False),
        _cap("account.link.status", actors=["memo", "app"], requires_project=False),
    ]
    return ServiceCapabilities(
        service_version=config.service_version,
        catalog_revision=config.catalog_revision,
        operations=operations,
    )


class GatewayDispatcher:
    """统一处理 /authorize、/requests 及只读查询/结果交付复核。"""

    def __init__(
        self,
        *,
        root_app: FastAPI,
        config: GatewayIntegrationConfig,
        store: GatewayIntegrationStore,
    ) -> None:
        self.root_app = root_app
        self.config = config
        self.store = store
        self._capabilities = build_capabilities(config)
        self._capabilities_by_op = {
            op.operation_id: op for op in self._capabilities.operations
        }
        self._cached_gateway_client: GatewayServiceClient | None = None
        self._tenant_override_apps: dict[str, FastAPI] = {}

    def _get_gateway_client(
        self, tenant_app: FastAPI | None = None
    ) -> GatewayServiceClient | None:
        """解析可用的 GatewayServiceClient（优先使用注入实例，否则按配置延迟初始化）。"""
        for candidate_app in (self.root_app, tenant_app):
            if candidate_app is None:
                continue
            state = getattr(candidate_app, "state", None)
            if state is None:
                continue
            injected = getattr(state, "gateway_service_client", None) or getattr(
                state, "gateway_client", None
            )
            if injected is not None:
                return injected
        if self._cached_gateway_client is not None:
            return self._cached_gateway_client
        if (
            self.config.gateway_internal_base
            and self.config.service_private_key_path
            and self.config.service_client_id
        ):
            self._cached_gateway_client = GatewayServiceClient(self.config)
            return self._cached_gateway_client
        return None

    def _validate_envelope_consistency(
        self, claims: DelegationClaims, req: AuthorizationRequest
    ) -> None:
        if req.request_id != claims.request_id:
            raise GatewayContractError(
                status_code=422,
                code="INVALID_ARGUMENTS",
                message="Body request_id does not match delegation JWT request_id.",
                request_id=claims.request_id,
            )
        if req.attempt_id != claims.attempt_id:
            raise GatewayContractError(
                status_code=422,
                code="INVALID_ARGUMENTS",
                message="Body attempt_id does not match delegation JWT attempt_id.",
                request_id=claims.request_id,
            )
        if req.operation_id != claims.operation_id:
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Body operation_id does not match delegation JWT operation_id.",
                request_id=claims.request_id,
            )

    def _resolve_owner_did(
        self, claims: DelegationClaims, resource: ResourceRefs
    ) -> str | None:
        account_id = resource.account_id or claims.account_id
        owner = resource.owner_memo_did or claims.owner_memo_did or claims.memo_did
        if owner and account_id and not owner.startswith("did:memo:account:"):
            self.store.upgrade_account_to_memo_did(
                self.config.environment, account_id, owner
            )
        if owner:
            return owner
        if account_id:
            return f"did:memo:account:{account_id}"
        return None

    def _legacy_tenant_path_override(self, namespace: str) -> Path | None:
        try:
            with self.store.root_store.connect() as db:
                row = db.execute(
                    """SELECT db_path FROM gateway_legacy_tenant_paths
                       WHERE namespace = ?""",
                    (namespace,),
                ).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None or not str(row["db_path"] or "").strip():
            return None
        path = Path(str(row["db_path"])).resolve()
        return path if path.is_file() else None

    def _tenant_app_for_namespace(self, namespace: str) -> FastAPI:
        override_path = self._legacy_tenant_path_override(namespace)
        if override_path is None:
            return tenant_manager(self.root_app).for_space(namespace)
        cache_key = f"{namespace}:{override_path}"
        cached = self._tenant_override_apps.get(cache_key)
        if cached is not None:
            return cached
        store = VaultStore(override_path.parent)
        store.database_path = override_path
        store.evidence_dir = override_path.parent / "evidence"
        store.data_vault_dir = override_path.parent / "data_vault"
        app = FastAPI()
        app.state.vault_store = store
        app.state.everos_adapter = getattr(
            self.root_app.state, "everos_adapter", None
        )
        configure_gateway(app, store, app.state.everos_adapter)
        self._tenant_override_apps[cache_key] = app
        return app

    def _tenant_store_for_namespace(self, namespace: str) -> VaultStore:
        return self._tenant_app_for_namespace(namespace).state.vault_store

    def _hydrate_space(self, space: dict[str, Any]) -> dict[str, Any]:
        """历史关联空间（memo_vault_legacy）实时同步租户库全部 project_id，支持双向项目可见。"""
        if (
            str(space.get("platform") or "") != "memo_vault_legacy"
            or str(space.get("status") or "active") != "active"
        ):
            return space
        try:
            tenant_store = self._tenant_store_for_namespace(space["_namespace"])
            live_pids = [str(p["project_id"]) for p in tenant_store.list_projects()]
        except Exception:
            return space
        merged: list[str] = []
        seen: set[str] = set()
        for pid in [*space.get("project_ids", []), *live_pids]:
            if pid and pid not in seen:
                seen.add(pid)
                merged.append(pid)
        hydrated = {**space, "project_ids": merged}
        if not hydrated.get("_root_project_id") and merged:
            hydrated["_root_project_id"] = merged[0]
        return hydrated

    def _require_space(
        self,
        claims: DelegationClaims,
        resource: ResourceRefs,
        request_id: str,
        *,
        write_required: bool,
    ) -> dict[str, Any]:
        space_id = resource.space_id or claims.space_id
        if not space_id:
            raise GatewayContractError(
                status_code=404,
                code="SPACE_NOT_FOUND",
                message="space_id is required.",
                request_id=request_id,
            )
        space = self.store.get_space(self.config.environment, space_id)
        if space is None:
            raise GatewayContractError(
                status_code=404,
                code="SPACE_NOT_FOUND",
                message="Memory space not found.",
                request_id=request_id,
            )
        if str(space.get("status") or "active") != "active":
            raise GatewayContractError(
                status_code=403,
                code="ACCOUNT_LINK_REVOKED",
                message="Memory space is archived because its account link was revoked.",
                request_id=request_id,
            )
        if claims.actor_type != "service":
            ok, reason = self._check_space_access(
                claims=claims, space=space, write_required=write_required
            )
            if not ok:
                raise GatewayContractError(
                    status_code=403,
                    code=reason or "PERMISSION_DENIED",
                    message="Not authorized to access this memory space.",
                    request_id=request_id,
                )
        return self._hydrate_space(space)

    def _check_space_access(
        self,
        *,
        claims: DelegationClaims,
        space: dict[str, Any],
        write_required: bool,
    ) -> tuple[bool, str | None]:
        if str(space.get("status") or "active") != "active":
            return False, "ACCOUNT_LINK_REVOKED"
        owner_did = space["owner_memo_did"]
        caller_did = claims.memo_did or (
            f"did:memo:account:{claims.account_id}" if claims.account_id else None
        )
        if (
            claims.account_id
            and claims.memo_did
            and not claims.memo_did.startswith("did:memo:account:")
            and owner_did == f"did:memo:account:{claims.account_id}"
        ):
            self.store.upgrade_account_to_memo_did(
                self.config.environment, claims.account_id, claims.memo_did
            )
            owner_did = claims.memo_did
        if claims.actor_type in {"memo", "app"}:
            if caller_did != owner_did and not claims.grant_id:
                return False, "PERMISSION_DENIED"
            return True, None
        if claims.actor_type == "agent":
            if write_required:
                return False, "PERMISSION_DENIED"
            if claims.grant_id:
                return True, None
            if claims.memo_did and claims.memo_did != owner_did:
                return False, "PERMISSION_DENIED"
            if (
                space["agent_did"]
                and claims.agent_did
                and space["agent_did"] != claims.agent_did
            ):
                return False, "AGENT_BINDING_CHANGED"
            if not space["agent_did"]:
                return False, "PROJECT_SCOPE_DENIED"
            return True, None
        return False, "PERMISSION_DENIED"

    def _parse_input(
        self, model_cls: type[Any], raw_input: dict[str, Any], request_id: str
    ) -> Any:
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

    # --- POST /authorize（严格只读无副作用） ---

    def authorize(
        self, claims: DelegationClaims, req: AuthorizationRequest
    ) -> AuthorizationDecision:
        self._validate_envelope_consistency(claims, req)
        cap = self._capabilities_by_op.get(req.operation_id)
        if cap is None or not cap.enabled:
            raise GatewayContractError(
                status_code=422,
                code="OPERATION_NOT_SUPPORTED",
                message=f"Operation '{req.operation_id}' is not supported.",
                request_id=req.request_id,
            )

        valid_until = (datetime.now(UTC) + timedelta(minutes=5)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

        if claims.actor_type not in cap.allowed_actor_types:
            return AuthorizationDecision(
                request_id=req.request_id,
                allowed=False,
                reason_code="PERMISSION_DENIED",
                resource=None,
                valid_until=None,
                quote_basis=None,
            )

        if req.operation_id in {"artifact.link_data_did", "settlement.record"}:
            return AuthorizationDecision(
                request_id=req.request_id,
                allowed=claims.actor_type == "service",
                reason_code=None
                if claims.actor_type == "service"
                else "PERMISSION_DENIED",
                resource=req.resource,
                valid_until=valid_until if claims.actor_type == "service" else None,
                quote_basis=None,
            )

        owner_did = self._resolve_owner_did(claims, req.resource)
        if not owner_did:
            return AuthorizationDecision(
                request_id=req.request_id,
                allowed=False,
                reason_code="PERMISSION_DENIED",
                resource=None,
                valid_until=None,
                quote_basis=None,
            )

        if (
            not cap.requires_product_grant
            and claims.actor_type in {"memo", "app"}
            and claims.memo_did
            and claims.memo_did != owner_did
        ):
            return AuthorizationDecision(
                request_id=req.request_id,
                allowed=False,
                reason_code="PERMISSION_DENIED",
                resource=None,
                valid_until=None,
                quote_basis=None,
            )

        resolved_resource = ResourceRefs(owner_memo_did=owner_did)
        space_id = req.resource.space_id or claims.space_id

        if req.operation_id == "space.list":
            self._parse_input(SpaceListInput, req.input, req.request_id)
        elif req.operation_id == "space.ensure":
            parsed = self._parse_input(SpaceEnsureInput, req.input, req.request_id)
            existing = self.store.get_space_by_key(
                self.config.environment, owner_did, parsed.client_space_key
            )
            if existing is not None:
                resolved_resource.space_id = existing["space_id"]
                resolved_resource.project_ids = list(existing["project_ids"])
        elif space_id:
            if req.operation_id == "space.update":
                self._parse_input(SpaceUpdateInput, req.input, req.request_id)
            elif req.operation_id == "project.create":
                self._parse_input(ProjectCreateInput, req.input, req.request_id)
            elif req.operation_id == "project.list":
                self._parse_input(ProjectListInput, req.input, req.request_id)
            space = self.store.get_space(self.config.environment, space_id)
            if space is None:
                return AuthorizationDecision(
                    request_id=req.request_id,
                    allowed=False,
                    reason_code="SPACE_NOT_FOUND",
                    resource=None,
                    valid_until=None,
                    quote_basis=None,
                )
            if claims.actor_type == "agent":
                assert_agent_space_access(
                    self.store,
                    claims,
                    space["space_id"],
                    req.resource.project_id,
                )
            write_ops = {
                "space.update",
                "project.create",
                "memory.update",
                "memory.delete",
                "memory.withdraw",
                "candidate.confirm",
                "candidate.reject",
                "capture.web",
                "capture.conversation",
                "capture.extract",
                "import.create",
                "job.retry",
                "job.cancel",
                "chat.create",
                "chat.update",
                "chat.delete",
                "chat.attachment",
                "chat.message",
                "chat.cancel",
                "grant.create",
                "grant.revoke",
                "pack.draft",
            }
            ok, reason = self._check_space_access(
                claims=claims, space=space, write_required=req.operation_id in write_ops
            )
            if not ok:
                return AuthorizationDecision(
                    request_id=req.request_id,
                    allowed=False,
                    reason_code=reason,
                    resource=None,
                    valid_until=None,
                    quote_basis=None,
                )
            allowed_projects = list(self._hydrate_space(space)["project_ids"])
            if claims.project_ids:
                allowed_projects = [
                    pid for pid in allowed_projects if pid in set(claims.project_ids)
                ]
                if not allowed_projects:
                    return AuthorizationDecision(
                        request_id=req.request_id,
                        allowed=False,
                        reason_code="PROJECT_SCOPE_DENIED",
                        resource=None,
                        valid_until=None,
                        quote_basis=None,
                    )
            if req.resource.project_id and req.resource.project_id not in set(
                allowed_projects
            ):
                return AuthorizationDecision(
                    request_id=req.request_id,
                    allowed=False,
                    reason_code="PROJECT_SCOPE_DENIED",
                    resource=None,
                    valid_until=None,
                    quote_basis=None,
                )
            resolved_resource.owner_memo_did = space["owner_memo_did"]
            resolved_resource.space_id = space["space_id"]
            resolved_resource.project_ids = (
                [req.resource.project_id]
                if req.resource.project_id
                else allowed_projects
            )

        if req.resource.grant_id or claims.grant_id:
            resolved_resource.grant_id = req.resource.grant_id or claims.grant_id
            resolved_resource.grant_revision = (
                req.resource.grant_revision or claims.grant_revision
            )

        quote_basis = QuoteBasis(
            resource_fingerprint=canonical_sha256(
                {
                    "operation_id": req.operation_id,
                    "resource": resolved_resource.model_dump(exclude_none=True),
                }
            ),
            quantities=[
                QuoteQuantity(
                    metric=cap.meters[0].metric,
                    unit=cap.meters[0].unit,
                    quantity="1",
                    measurement=cap.meters[0].measurement,
                )
            ],
        )
        return AuthorizationDecision(
            request_id=req.request_id,
            allowed=True,
            reason_code=None,
            resource=resolved_resource,
            valid_until=valid_until,
            quote_basis=quote_basis,
        )

    # --- POST /requests（幂等执行与回执落库） ---

    async def execute(
        self, claims: DelegationClaims, req: ExecuteRequest
    ) -> tuple[int, ExecutionResponse]:
        self._validate_envelope_consistency(claims, req)

        # Agent 与空间绑定变更（换绑/解绑）后立即复核绑定与项目范围，越权 403 且零计费。
        request_space_id = req.resource.space_id or claims.space_id
        if claims.actor_type == "agent" and request_space_id:
            assert_agent_space_access(
                self.store,
                claims,
                request_space_id,
                req.resource.project_id,
            )

        # 1. 持久化幂等检查（同键同意图复用原结果，同键异意图 409）
        existing = self.store.get_request(req.request_id)
        if existing is not None:
            if existing["request_fingerprint"] != req.request_fingerprint:
                raise GatewayContractError(
                    status_code=409,
                    code="IDEMPOTENCY_CONFLICT",
                    message="request_id was already used with a different request_fingerprint.",
                    request_id=req.request_id,
                )
            saved_receipt = (
                self.store.get_receipt(existing["receipt_id"])
                if existing.get("receipt_id")
                else None
            )
            saved_result = (
                json.loads(existing["result_json"])
                if existing.get("result_json") is not None
                else None
            )
            saved_error = (
                ExecutionErrorDetail.model_validate(json.loads(existing["error_json"]))
                if existing.get("error_json")
                else None
            )
            response = ExecutionResponse(
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                provider_request_id=existing["provider_request_id"],
                execution_status=existing["execution_status"],
                job_id=existing.get("job_id"),
                result=saved_result,
                error=saved_error,
                receipt=VaultReceipt.model_validate(saved_receipt)
                if saved_receipt
                else None,
            )
            return int(existing["http_status"]), response

        # 2. 校验操作支持与主体权限
        cap = self._capabilities_by_op.get(req.operation_id)
        if cap is None or not cap.enabled:
            raise GatewayContractError(
                status_code=422,
                code="OPERATION_NOT_SUPPORTED",
                message=f"Operation '{req.operation_id}' is not supported.",
                request_id=req.request_id,
            )
        if claims.actor_type not in cap.allowed_actor_types:
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message=f"Actor type '{claims.actor_type}' is not allowed for '{req.operation_id}'.",
                request_id=req.request_id,
            )

        # 3. 计费模式校验（P0 free 绕过旧独立支付；P1 gateway_managed 核验订单引用）
        if req.billing.mode == "gateway_managed":
            if (
                not req.billing.quote_id
                or not req.billing.order_id
                or not req.billing.authorization_id
            ):
                raise GatewayContractError(
                    status_code=403,
                    code="ORDER_NOT_AUTHORIZED",
                    message="gateway_managed billing requires valid quote_id, order_id and authorization_id.",
                    request_id=req.request_id,
                )
            if (
                claims.billing_authorization_id
                and claims.billing_authorization_id != req.billing.authorization_id
            ):
                raise GatewayContractError(
                    status_code=403,
                    code="ORDER_NOT_AUTHORIZED",
                    message="Billing authorization_id mismatch with delegation token.",
                    request_id=req.request_id,
                )

        # 4. 分发执行具体业务操作
        raw_meters: list[dict[str, Any]] | None = None
        delivery_blob: dict[str, Any] | None = None
        job_id: str | None = None
        execution_status = "succeeded"
        usage_complete = True

        op = req.operation_id
        if op == "space.list":
            http_status, result_payload = self._op_space_list(claims, req)
        elif op == "space.ensure":
            http_status, result_payload = self._op_space_ensure(claims, req)
        elif op == "space.update":
            http_status, result_payload = self._op_space_update(claims, req)
        elif op == "project.list":
            http_status, result_payload = self._op_project_list(claims, req)
        elif op == "project.create":
            http_status, result_payload = self._op_project_create(claims, req)
        elif op in {
            "artifact.list",
            "artifact.describe",
            "artifact.download",
            "artifact.link_data_did",
        }:
            http_status, result_payload, raw_meters, delivery_blob = (
                self._dispatch_artifacts(claims, req)
            )
        elif op in {
            "capture.web",
            "capture.conversation",
            "capture.list",
            "capture.status",
            "capture.extract",
        }:
            http_status, result_payload, raw_meters = await self._dispatch_capture(
                claims, req
            )
            if (
                http_status == 202
                and isinstance(result_payload, dict)
                and result_payload.get("job_id")
            ):
                job_id = str(result_payload["job_id"])
                execution_status = "accepted"
                usage_complete = False
        elif op in {
            "memory.list",
            "memory.detail",
            "memory.update",
            "memory.delete",
            "memory.withdraw",
            "candidate.list",
            "candidate.confirm",
            "candidate.reject",
        }:
            http_status, result_payload, raw_meters = await self._dispatch_memories(
                claims, req
            )
        elif op in {
            "capability.list",
            "grant.list",
            "grant.create",
            "grant.revoke",
            "grant.audit",
            "pack.preview",
            "pack.draft",
            "pack.info",
            "pack.deliver",
            "memory.search",
            "memory.get",
            "evidence.get",
            "context.build",
        }:
            (
                http_status,
                result_payload,
                raw_meters,
                delivery_blob,
            ) = await self._dispatch_grants_external(claims, req)
        elif op in {
            "import.preview",
            "import.create",
            "job.status",
            "job.retry",
            "job.cancel",
        }:
            http_status, result_payload, raw_meters = (
                await self._dispatch_imports_jobs(claims, req)
            )
            if http_status == 202:
                execution_status = "accepted"
                usage_complete = False
                if isinstance(result_payload, dict) and result_payload.get("job_id"):
                    job_id = str(result_payload["job_id"])
        elif op in {
            "chat.list",
            "chat.create",
            "chat.detail",
            "chat.update",
            "chat.delete",
            "chat.attachment",
            "chat.message",
            "chat.cancel",
        }:
            http_status, result_payload, raw_meters = await self._dispatch_chat(
                claims, req
            )
            if http_status == 202:
                chat_status = (
                    str(result_payload.get("status"))
                    if isinstance(result_payload, dict)
                    and result_payload.get("status")
                    else "accepted"
                )
                execution_status = (
                    chat_status
                    if chat_status in {"accepted", "running", "succeeded"}
                    else "accepted"
                )
                usage_complete = execution_status == "succeeded"
        elif op == "settlement.record":
            http_status, result_payload, raw_meters = op_settlement_record(
                self.store,
                claims=claims,
                target_request_id=req.resource.target_request_id,
                request_id=req.request_id,
                raw_input=req.input,
            )
        elif op in {
            "account.link.discover",
            "account.link.preview",
            "account.link.confirm",
            "account.link.unlink",
            "account.link.status",
        }:
            http_status, result_payload, raw_meters = self._dispatch_account_link(
                claims, req
            )
        else:
            raise GatewayContractError(
                status_code=422,
                code="OPERATION_NOT_SUPPORTED",
                message=f"Operation '{op}' is not implemented.",
                request_id=req.request_id,
            )

        # 5. 构建标准回执、持久化二进制交付（如有）与计量事件
        now_iso = utc_now_rfc3339()
        provider_request_id = f"vpr_{uuid.uuid4().hex[:16]}"
        receipt_id = f"vr_{uuid.uuid4().hex[:16]}"
        delivery_id = (
            str(delivery_blob["delivery_id"])
            if (delivery_blob and delivery_blob.get("delivery_id"))
            else f"vd_{uuid.uuid4().hex[:16]}"
        )

        blob_path_str: str | None = None
        result_filename: str | None = None
        if delivery_blob is not None:
            blob_bytes = bytes(delivery_blob["bytes"])
            deliveries_dir = self.store.root_store.data_dir / "gateway_deliveries"
            deliveries_dir.mkdir(parents=True, exist_ok=True)
            blob_file = deliveries_dir / f"{req.request_id}.bin"
            blob_file.write_bytes(blob_bytes)
            blob_path_str = str(blob_file)
            result_filename = (
                str(delivery_blob["filename"])
                if delivery_blob.get("filename")
                else None
            )
            media_type = str(delivery_blob["media_type"])
            content_hash = str(
                delivery_blob.get("content_sha256") or sha256_hex(blob_bytes)
            )
            byte_len = str(delivery_blob.get("byte_length") or len(blob_bytes))
        else:
            canonical_bytes = canonical_json_bytes(result_payload)
            media_type = "application/json"
            content_hash = sha256_hex(canonical_bytes)
            byte_len = str(len(canonical_bytes))

        if raw_meters is None:
            meter_events = [
                MeterEvent(
                    meter_event_id=f"me_{req.request_id}_{op.replace('.', '_')}",
                    attempt_id=req.attempt_id,
                    metric="operation_completed_count",
                    unit="call",
                    quantity="1",
                    measurement="actual",
                    source="vault",
                    observed_at=now_iso,
                )
            ]
        else:
            meter_events = [MeterEvent.model_validate(m) for m in raw_meters]

        delivery = ProductDelivery(
            delivery_id=delivery_id,
            state="pending" if http_status == 202 else "available",
            result_ref=f"res_{req.request_id}",
            media_type=media_type,
            content_sha256=content_hash,
            byte_length=byte_len,
        )
        receipt = VaultReceipt(
            receipt_id=receipt_id,
            request_id=req.request_id,
            provider_request_id=provider_request_id,
            revision=1,
            operation_id=op,
            occurred_at=now_iso,
            execution_status=execution_status,
            delivery=delivery,
            usage_complete=usage_complete,
            usage=meter_events,
        )

        actor_dict = {
            "actor_type": claims.actor_type,
            "memo_did": claims.memo_did,
            "agent_did": claims.agent_did,
            "agent_relation_revision": claims.agent_relation_revision,
            "app_id": claims.app_id,
        }
        self.store.save_execution_result(
            request_id=req.request_id,
            environment=self.config.environment,
            parent_request_id=req.parent_request_id,
            operation_id=op,
            actor=actor_dict,
            resource=req.resource.model_dump(exclude_none=True),
            request_fingerprint=req.request_fingerprint,
            provider_request_id=provider_request_id,
            execution_status=execution_status,
            http_status=http_status,
            job_id=job_id,
            result=result_payload,
            result_blob_path=blob_path_str,
            result_filename=result_filename,
            result_media_type=media_type,
            content_sha256=content_hash,
            byte_length=byte_len,
            billing=req.billing.model_dump(),
            error=None,
            receipt=receipt.model_dump(),
        )

        return http_status, ExecutionResponse(
            request_id=req.request_id,
            attempt_id=req.attempt_id,
            provider_request_id=provider_request_id,
            execution_status=execution_status,
            job_id=job_id,
            result=result_payload,
            error=None,
            receipt=receipt,
        )

    # --- 子模块路由分发 ---

    def _dispatch_artifacts(
        self, claims: DelegationClaims, req: ExecuteRequest
    ) -> tuple[int, dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
        write_req = req.operation_id == "artifact.link_data_did"
        space = self._require_space(
            claims, req.resource, req.request_id, write_required=write_req
        )
        tenant_store = self._tenant_store_for_namespace(space["_namespace"])
        allowed_pids = set(claims.project_ids) if claims.project_ids else None

        if req.operation_id == "artifact.list":
            st, res, meters = op_artifact_list(
                tenant_store,
                space=space,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
                project_id=req.resource.project_id,
                allowed_project_ids=allowed_pids,
            )
            return st, res, meters, None

        artifact_id = req.resource.artifact_id
        version_id = req.resource.version_id
        if not artifact_id or not version_id:
            raise GatewayContractError(
                status_code=422,
                code="INVALID_ARGUMENTS",
                message="artifact_id and version_id are required in resource.",
                request_id=req.request_id,
            )

        if req.operation_id == "artifact.describe":
            st, res, meters = op_artifact_describe(
                tenant_store,
                space=space,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                artifact_id=artifact_id,
                version_id=version_id,
                allowed_project_ids=allowed_pids,
            )
            return st, res, meters, None

        if req.operation_id == "artifact.download":
            st, dl, meters = op_artifact_download(
                tenant_store,
                space=space,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                artifact_id=artifact_id,
                version_id=version_id,
                allowed_project_ids=allowed_pids,
            )
            blob = {
                "bytes": dl["bytes"],
                "media_type": dl["media_type"],
                "content_sha256": dl["content_sha256"],
                "byte_length": dl["byte_length"],
                "filename": dl["name"],
            }
            meta_result = {
                "artifact_id": dl["artifact_id"],
                "version_id": dl["version_id"],
                "name": dl["name"],
                "media_type": dl["media_type"],
                "byte_length": dl["byte_length"],
                "content_sha256": dl["content_sha256"],
                "result_url": f"/v1/gateway/calls/{req.request_id}/result",
            }
            return st, meta_result, meters, blob

        st, res, meters = op_artifact_link_data_did(
            tenant_store,
            space=space,
            request_id=req.request_id,
            attempt_id=req.attempt_id,
            artifact_id=artifact_id,
            version_id=version_id,
            raw_input=req.input,
        )
        return st, res, meters, None

    async def _dispatch_capture(
        self, claims: DelegationClaims, req: ExecuteRequest
    ) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
        op = req.operation_id
        if op in {"capture.web", "capture.conversation"}:
            space = self._require_space(
                claims, req.resource, req.request_id, write_required=True
            )
            project_id = req.resource.project_id or space["_root_project_id"]
            if project_id not in set(space["project_ids"]):
                raise GatewayContractError(
                    status_code=403,
                    code="PROJECT_SCOPE_DENIED",
                    message="Target project_id does not belong to this space.",
                    request_id=req.request_id,
                )
            tenant_app = self._tenant_app_for_namespace(space["_namespace"])
            fn = op_capture_web if op == "capture.web" else op_capture_conversation
            return await fn(
                tenant_app,
                space=space,
                project_id=project_id,
                claims=claims,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )

        owner_did = self._resolve_owner_did(claims, req.resource)
        if not owner_did:
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Owner MEMO DID is required.",
                request_id=req.request_id,
            )
        requested_space_id = req.resource.space_id or claims.space_id
        if requested_space_id:
            space = self._require_space(
                claims,
                req.resource,
                req.request_id,
                write_required=(op == "capture.extract"),
            )
            tenant_app = self._tenant_app_for_namespace(space["_namespace"])
            all_spaces = [space]
            target_spaces = [space]
        else:
            link = resolve_or_sync_unified_link(
                self.store,
                claims,
                owner_did=owner_did,
                account_id=req.resource.account_id or claims.account_id,
                ensure_legacy_space=False,
            )
            if link is None:
                if op == "capture.list":
                    return 200, {"items": [], "next_cursor": None}, []
                raise GatewayContractError(
                    status_code=404,
                    code="DELIVERY_NOT_FOUND",
                    message="Delivery record not found.",
                    request_id=req.request_id,
                )
            tenant_app = self._tenant_app_for_namespace(link["namespace"])
            all_spaces = self.store.list_spaces(
                environment=self.config.environment,
                owner_memo_did=owner_did,
                status="active",
            )
            target_spaces = all_spaces

        if op == "capture.list":
            return await op_capture_list(
                tenant_app,
                spaces=target_spaces,
                claims=claims,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
                project_id=req.resource.project_id,
            )

        cap_req_id = req.resource.capture_request_id
        if not cap_req_id:
            raise GatewayContractError(
                status_code=422,
                code="INVALID_ARGUMENTS",
                message="capture_request_id is required.",
                request_id=req.request_id,
            )
        space_lookup: dict[str, str] = {}
        for sp in all_spaces:
            for pid in sp["project_ids"]:
                space_lookup[pid] = sp["space_id"]

        if op == "capture.status":
            return await op_capture_status(
                tenant_app,
                space_lookup=space_lookup,
                claims=claims,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                capture_request_id=cap_req_id,
            )

        # capture.extract
        space = (
            self._require_space(
                claims, req.resource, req.request_id, write_required=True
            )
            if (req.resource.space_id or claims.space_id)
            else (all_spaces[0] if all_spaces else None)
        )
        if space is None:
            raise GatewayContractError(
                status_code=404,
                code="DELIVERY_NOT_FOUND",
                message="No space found for capture extraction.",
                request_id=req.request_id,
            )
        return await op_capture_extract(
            tenant_app,
            space=space,
            claims=claims,
            request_id=req.request_id,
            attempt_id=req.attempt_id,
            capture_request_id=cap_req_id,
        )

    async def _dispatch_memories(
        self, claims: DelegationClaims, req: ExecuteRequest
    ) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
        op = req.operation_id
        write_ops = {
            "memory.update",
            "memory.delete",
            "memory.withdraw",
            "candidate.confirm",
            "candidate.reject",
        }
        space = self._require_space(
            claims, req.resource, req.request_id, write_required=op in write_ops
        )
        tenant_app = self._tenant_app_for_namespace(space["_namespace"])

        if op == "memory.list":
            project_id = req.resource.project_id or space["_root_project_id"]
            return await op_memory_list(
                tenant_app,
                space=space,
                project_id=project_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
        if op in {"memory.detail", "memory.update", "memory.delete", "memory.withdraw"}:
            project_id = req.resource.project_id or space["_root_project_id"]
            memory_id = req.resource.memory_id
            if not memory_id:
                raise GatewayContractError(
                    status_code=422,
                    code="INVALID_ARGUMENTS",
                    message="memory_id is required.",
                    request_id=req.request_id,
                )
            if op == "memory.detail":
                return await op_memory_detail(
                    tenant_app,
                    space=space,
                    project_id=project_id,
                    memory_id=memory_id,
                    request_id=req.request_id,
                    attempt_id=req.attempt_id,
                )
            fn = {
                "memory.update": op_memory_update,
                "memory.delete": op_memory_delete,
                "memory.withdraw": op_memory_withdraw,
            }[op]
            return await fn(
                tenant_app,
                space=space,
                project_id=project_id,
                memory_id=memory_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )

        if op == "candidate.list":
            return await op_candidate_list(
                tenant_app,
                space=space,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
                project_id=req.resource.project_id,
                batch_id=req.resource.batch_id,
            )

        candidate_id = req.resource.candidate_id
        if not candidate_id:
            raise GatewayContractError(
                status_code=422,
                code="INVALID_ARGUMENTS",
                message="candidate_id is required.",
                request_id=req.request_id,
            )
        if op == "candidate.confirm":
            target_pid = req.resource.project_id or space["_root_project_id"]
            return await op_candidate_confirm(
                tenant_app,
                space=space,
                candidate_id=candidate_id,
                target_project_id=target_pid,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
        return await op_candidate_reject(
            tenant_app,
            space=space,
            candidate_id=candidate_id,
            request_id=req.request_id,
            attempt_id=req.attempt_id,
            raw_input=req.input,
        )

    async def _dispatch_grants_external(
        self, claims: DelegationClaims, req: ExecuteRequest
    ) -> tuple[int, dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
        op = req.operation_id
        owner_did = self._resolve_owner_did(claims, req.resource) or ""
        space_id = req.resource.space_id or claims.space_id
        space = (
            self.store.get_space(self.config.environment, space_id)
            if space_id
            else None
        )
        if space is not None and op in {"grant.list", "grant.audit"}:
            space = self._require_space(
                claims, req.resource, req.request_id, write_required=False
            )

        # 解析租户应用
        tenant_app: FastAPI | None = None
        if space is not None:
            tenant_app = self._tenant_app_for_namespace(space["_namespace"])
            owner_did = space["owner_memo_did"]
        elif owner_did:
            link = self.store.get_memo_did_link(self.config.environment, owner_did)
            if link is not None:
                tenant_app = self._tenant_app_for_namespace(link["namespace"])

        if op == "capability.list":
            st, res, meters = op_capability_list(
                tenant_app,
                service_version=self.config.service_version,
                capabilities_ops=[
                    o.model_dump(exclude_none=True)
                    for o in self._capabilities.operations
                ],
                claims=claims,
                space=space,
                grant_id=req.resource.grant_id or claims.grant_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
            )
            return st, res, meters, None

        if tenant_app is None:
            if op == "grant.list":
                return 200, {"items": [], "next_cursor": None}, [], None
            raise GatewayContractError(
                status_code=404,
                code="SPACE_NOT_FOUND",
                message="Target Vault tenant or space does not exist.",
                request_id=req.request_id,
            )

        if op == "grant.list":
            st, res, meters = op_grant_list(
                tenant_app,
                space=space,
                owner_memo_did=owner_did,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
            return st, res, meters, None

        if op == "grant.create":
            space = self._require_space(
                claims, req.resource, req.request_id, write_required=True
            )
            pids = req.resource.project_ids or list(space["project_ids"])
            st, res, meters = await op_grant_create(
                tenant_app,
                space=space,
                project_ids=pids,
                draft_id=req.resource.draft_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
            return st, res, meters, None

        if op == "grant.revoke":
            grant_id = req.resource.grant_id
            if not grant_id:
                raise GatewayContractError(
                    status_code=422,
                    code="INVALID_ARGUMENTS",
                    message="grant_id is required.",
                    request_id=req.request_id,
                )
            st, res, meters = op_grant_revoke(
                tenant_app,
                self.store,
                space=space,
                grant_id=grant_id,
                expected_revision=req.resource.grant_revision,
                owner_memo_did=owner_did,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
            )
            return st, res, meters, None

        if op == "grant.audit":
            grant_id = req.resource.grant_id
            if not grant_id:
                raise GatewayContractError(
                    status_code=422,
                    code="INVALID_ARGUMENTS",
                    message="grant_id is required.",
                    request_id=req.request_id,
                )
            st, res, meters = op_grant_audit(
                tenant_app,
                grant_id=grant_id,
                owner_memo_did=owner_did,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
            return st, res, meters, None

        if op == "pack.preview":
            space = self._require_space(
                claims, req.resource, req.request_id, write_required=False
            )
            pids = req.resource.project_ids or list(space["project_ids"])
            st, res, meters = await op_pack_preview(
                tenant_app,
                space=space,
                project_ids=pids,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
            return st, res, meters, None

        if op == "pack.draft":
            space = self._require_space(
                claims, req.resource, req.request_id, write_required=True
            )
            pids = req.resource.project_ids or list(space["project_ids"])
            st, res, meters = await op_pack_draft(
                tenant_app,
                space=space,
                project_ids=pids,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
            return st, res, meters, None

        grant_id = req.resource.grant_id or claims.grant_id
        if not grant_id:
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="grant_id is required for delegated external reads.",
                request_id=req.request_id,
            )

        if op in {"pack.info", "pack.deliver"}:
            pack_id = req.resource.pack_id
            if not pack_id:
                raise GatewayContractError(
                    status_code=422,
                    code="INVALID_ARGUMENTS",
                    message="pack_id is required.",
                    request_id=req.request_id,
                )
            if op == "pack.info":
                st, res, meters = await op_pack_info(
                    tenant_app,
                    claims=claims,
                    space=space,
                    grant_id=grant_id,
                    pack_id=pack_id,
                    request_id=req.request_id,
                    attempt_id=req.attempt_id,
                )
                return st, res, meters, None
            st, res, meters, blob = await op_pack_deliver(
                tenant_app,
                claims=claims,
                space=space,
                grant_id=grant_id,
                pack_id=pack_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
            )
            return st, res, meters, blob

        # memory.search / memory.get / evidence.get / context.build
        space = self._require_space(
            claims, req.resource, req.request_id, write_required=False
        )
        pids = (
            req.resource.project_ids or claims.project_ids or list(space["project_ids"])
        )
        if op == "memory.search":
            st, res, meters = await op_memory_search(
                tenant_app,
                claims=claims,
                space=space,
                grant_id=grant_id,
                project_ids=pids,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
            return st, res, meters, None
        if op == "memory.get":
            if not req.resource.memory_id:
                raise GatewayContractError(
                    status_code=422,
                    code="INVALID_ARGUMENTS",
                    message="memory_id is required.",
                    request_id=req.request_id,
                )
            st, res, meters = await op_memory_get(
                tenant_app,
                claims=claims,
                space=space,
                grant_id=grant_id,
                project_ids=pids,
                memory_id=req.resource.memory_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
            return st, res, meters, None
        if op == "evidence.get":
            if not req.resource.memory_id or not req.resource.evidence_id:
                raise GatewayContractError(
                    status_code=422,
                    code="INVALID_ARGUMENTS",
                    message="memory_id and evidence_id are required.",
                    request_id=req.request_id,
                )
            st, res, meters = await op_evidence_get(
                tenant_app,
                claims=claims,
                space=space,
                grant_id=grant_id,
                project_ids=pids,
                memory_id=req.resource.memory_id,
                evidence_id=req.resource.evidence_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
            return st, res, meters, None
        st, res, meters = await op_context_build(
            tenant_app,
            claims=claims,
            space=space,
            grant_id=grant_id,
            project_ids=pids,
            request_id=req.request_id,
            attempt_id=req.attempt_id,
            raw_input=req.input,
        )
        return st, res, meters, None

    async def _dispatch_imports_jobs(
        self, claims: DelegationClaims, req: ExecuteRequest
    ) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
        op = req.operation_id
        if op in {"import.preview", "import.create"}:
            space = self._require_space(
                claims,
                req.resource,
                req.request_id,
                write_required=(op == "import.create"),
            )
            project_id = req.resource.project_id or space["_root_project_id"]
            if project_id not in set(space["project_ids"]):
                raise GatewayContractError(
                    status_code=403,
                    code="PROJECT_SCOPE_DENIED",
                    message="Target project_id does not belong to this space.",
                    request_id=req.request_id,
                )
            tenant_app = self._tenant_app_for_namespace(space["_namespace"])
            gw_client = self._get_gateway_client(tenant_app)
            if op == "import.preview":
                return await op_import_preview(
                    tenant_app,
                    space=space,
                    project_id=project_id,
                    transfer_id=req.resource.transfer_id or "",
                    request_id=req.request_id,
                    attempt_id=req.attempt_id,
                    raw_input=req.input,
                    gateway_client=gw_client,
                )
            return await op_import_create(
                tenant_app,
                space=space,
                project_id=project_id,
                transfer_id=req.resource.transfer_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
                gateway_client=gw_client,
            )

        job_id = req.resource.job_id
        if not job_id:
            raise GatewayContractError(
                status_code=422,
                code="INVALID_ARGUMENTS",
                message="job_id is required.",
                request_id=req.request_id,
            )

        owner_did = self._resolve_owner_did(claims, req.resource)
        space_id = req.resource.space_id or claims.space_id
        tenant_app: FastAPI | None = None
        allowed_spaces: list[dict[str, Any]] = []
        if space_id:
            sp = self._require_space(
                claims,
                req.resource,
                req.request_id,
                write_required=(op in {"job.retry", "job.cancel"}),
            )
            tenant_app = self._tenant_app_for_namespace(sp["_namespace"])
            allowed_spaces = [sp]
        elif owner_did:
            link = self.store.get_memo_did_link(self.config.environment, owner_did)
            if link is not None:
                tenant_app = self._tenant_app_for_namespace(link["namespace"])
                allowed_spaces = self.store.list_spaces(
                    environment=self.config.environment,
                    owner_memo_did=owner_did,
                    status="active",
                )

        if tenant_app is None or not allowed_spaces:
            raise GatewayContractError(
                status_code=404,
                code="JOB_NOT_FOUND",
                message="Job not found.",
                request_id=req.request_id,
            )

        if op == "job.status":
            return await op_job_status(
                tenant_app,
                spaces=allowed_spaces,
                job_id=job_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
            )
        if op == "job.retry":
            return await op_job_retry(
                tenant_app,
                spaces=allowed_spaces,
                job_id=job_id,
                target_request_id=req.resource.target_request_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
        return await op_job_cancel(
            tenant_app,
            spaces=allowed_spaces,
            job_id=job_id,
            target_request_id=req.resource.target_request_id,
            request_id=req.request_id,
            attempt_id=req.attempt_id,
            raw_input=req.input,
        )

    async def _dispatch_chat(
        self, claims: DelegationClaims, req: ExecuteRequest
    ) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
        op = req.operation_id
        space = self._require_space(
            claims,
            req.resource,
            req.request_id,
            write_required=(op not in {"chat.list", "chat.detail"}),
        )
        tenant_app = self._tenant_app_for_namespace(space["_namespace"])

        if op == "chat.list":
            return await op_chat_list(
                tenant_app,
                space=space,
                project_id=req.resource.project_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
        if op == "chat.create":
            project_id = req.resource.project_id or space["_root_project_id"]
            return await op_chat_create(
                tenant_app,
                space=space,
                project_id=project_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
        if op == "chat.attachment":
            transfer_id = req.resource.transfer_id
            if not transfer_id:
                raise GatewayContractError(
                    status_code=422,
                    code="INVALID_ARGUMENTS",
                    message="transfer_id is required for chat.attachment.",
                    request_id=req.request_id,
                )
            project_id = req.resource.project_id or space["_root_project_id"]
            return await op_chat_attachment(
                tenant_app,
                space=space,
                project_id=project_id,
                transfer_id=transfer_id,
                session_id=req.resource.session_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                gateway_client=self._get_gateway_client(tenant_app),
            )

        session_id = req.resource.session_id
        if not session_id:
            raise GatewayContractError(
                status_code=422,
                code="INVALID_ARGUMENTS",
                message="session_id is required.",
                request_id=req.request_id,
            )
        if op == "chat.detail":
            return await op_chat_detail(
                tenant_app,
                space=space,
                session_id=session_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
        if op == "chat.update":
            return await op_chat_update(
                tenant_app,
                space=space,
                session_id=session_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
        if op == "chat.delete":
            return await op_chat_delete(
                tenant_app,
                space=space,
                session_id=session_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
            )
        if op == "chat.message":
            return await op_chat_message(
                tenant_app,
                self.store,
                space=space,
                session_id=session_id,
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                raw_input=req.input,
                gateway_client=self._get_gateway_client(tenant_app),
            )

        message_id = req.resource.message_id
        if not message_id:
            raise GatewayContractError(
                status_code=422,
                code="INVALID_ARGUMENTS",
                message="message_id is required for chat.cancel.",
                request_id=req.request_id,
            )
        return await op_chat_cancel(
            tenant_app,
            self.store,
            space=space,
            session_id=session_id,
            message_id=message_id,
            target_request_id=req.resource.target_request_id,
            request_id=req.request_id,
            attempt_id=req.attempt_id,
        )

    def _dispatch_account_link(
        self, claims: DelegationClaims, req: ExecuteRequest
    ) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
        handler = {
            "account.link.discover": op_account_link_discover,
            "account.link.preview": op_account_link_preview,
            "account.link.confirm": op_account_link_confirm,
            "account.link.unlink": op_account_link_unlink,
            "account.link.status": op_account_link_status,
        }[req.operation_id]
        result, meters = handler(self.store, claims, req.input)
        return 200, result, meters

    # --- 5 个 P0-A 空间与项目操作实现 ---

    def _op_space_list(
        self, claims: DelegationClaims, req: ExecuteRequest
    ) -> tuple[int, dict[str, Any]]:
        inp = self._parse_input(SpaceListInput, req.input, req.request_id)
        owner_did = self._resolve_owner_did(claims, req.resource)
        if not owner_did:
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Owner MEMO DID is required.",
                request_id=req.request_id,
            )
        caller_did = claims.memo_did or (
            f"did:memo:account:{claims.account_id}" if claims.account_id else None
        )
        if claims.actor_type in {"memo", "app"} and caller_did != owner_did:
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Cannot list spaces belonging to another MEMO DID.",
                request_id=req.request_id,
            )

        status_filter = inp.status or "active"
        agent_filter = inp.agent_did
        if claims.actor_type == "agent":
            if not claims.agent_did:
                raise GatewayContractError(
                    status_code=403,
                    code="PERMISSION_DENIED",
                    message="Agent actor requires agent_did.",
                    request_id=req.request_id,
                )
            if agent_filter and agent_filter != claims.agent_did:
                raise GatewayContractError(
                    status_code=403,
                    code="AGENT_BINDING_CHANGED",
                    message="Agent cannot query spaces bound to another agent_did.",
                    request_id=req.request_id,
                )
            agent_filter = claims.agent_did

        limit = inp.limit or 20
        binding = canonical_sha256(
            {
                "op": "space.list",
                "owner": owner_did,
                "platform": inp.platform,
                "agent_did": agent_filter,
                "status": status_filter,
            }
        )
        offset = _decode_cursor(inp.cursor, binding, req.request_id)

        link = resolve_or_sync_unified_link(
            self.store,
            claims,
            owner_did=owner_did,
            account_id=req.resource.account_id or claims.account_id,
            ensure_legacy_space=(claims.actor_type in {"memo", "app"}),
        )
        if link is None:
            return 200, {"items": [], "next_cursor": None}

        all_spaces = [
            self._hydrate_space(s)
            for s in self.store.list_spaces(
                environment=self.config.environment,
                owner_memo_did=owner_did,
                platform=inp.platform,
                agent_did=agent_filter,
                status=status_filter,
            )
        ]
        page_items = [_public_space(s) for s in all_spaces[offset : offset + limit]]
        next_cursor = (
            _encode_cursor(offset + limit, binding)
            if (offset + limit) < len(all_spaces)
            else None
        )
        return 200, {"items": page_items, "next_cursor": next_cursor}

    def _op_space_ensure(
        self, claims: DelegationClaims, req: ExecuteRequest
    ) -> tuple[int, dict[str, Any]]:
        inp = self._parse_input(SpaceEnsureInput, req.input, req.request_id)
        owner_did = self._resolve_owner_did(claims, req.resource)
        account_id = req.resource.account_id or claims.account_id
        caller_did = claims.memo_did or (
            f"did:memo:account:{claims.account_id}" if claims.account_id else None
        )
        if not owner_did or caller_did != owner_did:
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Only the MEMO owner or authorized app can ensure a space.",
                request_id=req.request_id,
            )

        existing = self.store.get_space_by_key(
            self.config.environment, owner_did, inp.client_space_key
        )
        if existing is not None:
            if existing["platform"] != inp.platform or (
                inp.agent_did is not None
                and existing["agent_did"] is not None
                and existing["agent_did"] != inp.agent_did
            ):
                raise GatewayContractError(
                    status_code=409,
                    code="SPACE_KEY_CONFLICT",
                    message="client_space_key already exists with a different platform or agent_did.",
                    request_id=req.request_id,
                )
            return 200, _public_space(existing)

        link = resolve_or_sync_unified_link(
            self.store,
            claims,
            owner_did=owner_did,
            account_id=account_id,
            ensure_legacy_space=False,
        ) or self.store.ensure_memo_did_link(
            self.config.environment, owner_did, account_id=account_id
        )
        tenant_store = self._tenant_store_for_namespace(link["namespace"])

        root_name = inp.display_name.strip() or inp.platform
        if root_name in {".", ".."} or "/" in root_name or "\\" in root_name:
            root_name = inp.platform
        try:
            root_project = tenant_store.create_project(
                name=root_name,
                parent_project_id=None,
                description=inp.description.strip(),
            )
        except ValueError:
            root_project = tenant_store.create_project(
                name=f"{root_name}-{uuid.uuid4().hex[:6]}",
                parent_project_id=None,
                description=inp.description.strip(),
            )

        try:
            created = self.store.create_space(
                environment=self.config.environment,
                owner_memo_did=owner_did,
                vault_user_id=link["vault_user_id"],
                namespace=link["namespace"],
                client_space_key=inp.client_space_key,
                platform=inp.platform,
                display_name=inp.display_name.strip(),
                description=inp.description.strip(),
                agent_did=inp.agent_did,
                root_project_id=str(root_project["project_id"]),
            )
        except sqlite3.IntegrityError as exc:
            raced = self.store.get_space_by_key(
                self.config.environment, owner_did, inp.client_space_key
            )
            if raced is not None and raced["platform"] == inp.platform:
                return 200, _public_space(raced)
            raise GatewayContractError(
                status_code=409,
                code="SPACE_KEY_CONFLICT",
                message="client_space_key conflict.",
                request_id=req.request_id,
            ) from exc

        return 201, _public_space(created)

    def _op_space_update(
        self, claims: DelegationClaims, req: ExecuteRequest
    ) -> tuple[int, dict[str, Any]]:
        inp = self._parse_input(SpaceUpdateInput, req.input, req.request_id)
        fields_set = inp.model_fields_set
        updates: dict[str, Any] = {}
        if "display_name" in fields_set and inp.display_name is not None:
            updates["display_name"] = inp.display_name.strip()
        if "description" in fields_set and inp.description is not None:
            updates["description"] = inp.description.strip()
        if "status" in fields_set and inp.status is not None:
            updates["status"] = inp.status
        has_agent_update = "agent_did" in fields_set

        if not updates and not has_agent_update:
            raise GatewayContractError(
                status_code=422,
                code="INVALID_ARGUMENTS",
                message="At least one mutable space field must be supplied.",
                request_id=req.request_id,
            )

        if has_agent_update:
            space_id = req.resource.space_id or claims.space_id
            if not space_id:
                raise GatewayContractError(
                    status_code=404,
                    code="SPACE_NOT_FOUND",
                    message="space_id is required.",
                    request_id=req.request_id,
                )
            # 严格跨账号校验、乐观锁 revision、冲突检测与审计落库由 rebind 操作统一负责。
            rebound = rebind_or_unlink_space_agent(
                self.store,
                claims,
                space_id,
                new_agent_did=inp.agent_did,
                expected_revision=inp.revision,
            )
            if updates:
                updated = self._update_space_metadata_at_revision(
                    space_id=space_id,
                    expected_revision=int(rebound["revision"]),
                    updates=updates,
                    request_id=req.request_id,
                )
            else:
                updated = self.store.get_space(self.config.environment, space_id)
                if updated is None:
                    raise GatewayContractError(
                        status_code=404,
                        code="SPACE_NOT_FOUND",
                        message="Memory space not found.",
                        request_id=req.request_id,
                    )
            return 200, _public_space(updated)

        space = self._require_space(
            claims, req.resource, req.request_id, write_required=True
        )
        updated = self.store.update_space(
            environment=self.config.environment,
            space_id=space["space_id"],
            expected_revision=inp.revision,
            updates=updates,
        )
        if updated is None:
            raise GatewayContractError(
                status_code=409,
                code="SPACE_REVISION_CONFLICT",
                message="Space revision does not match current version.",
                request_id=req.request_id,
            )
        return 200, _public_space(updated)

    def _update_space_metadata_at_revision(
        self,
        *,
        space_id: str,
        expected_revision: int,
        updates: dict[str, Any],
        request_id: str,
    ) -> dict[str, Any]:
        """在已通过 rebind 乐观锁校验的 revision 上合并更新展示元数据。"""
        fields = [
            field
            for field in ("display_name", "description", "status")
            if field in updates
        ]
        set_parts = [f"{field} = ?" for field in fields]
        set_parts.append("updated_at = ?")
        params: list[Any] = [updates[field] for field in fields]
        params.extend(
            [
                utc_now_rfc3339(),
                self.config.environment,
                space_id,
                expected_revision,
            ]
        )
        with self.store.root_store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute(
                f"""UPDATE gateway_agent_spaces
                    SET {", ".join(set_parts)}
                    WHERE environment = ? AND space_id = ? AND revision = ?""",
                params,
            )
            if cur.rowcount == 0:
                raise GatewayContractError(
                    status_code=409,
                    code="SPACE_REVISION_CONFLICT",
                    message="Space revision does not match current version.",
                    request_id=request_id,
                )
        updated = self.store.get_space(self.config.environment, space_id)
        if updated is None:
            raise GatewayContractError(
                status_code=404,
                code="SPACE_NOT_FOUND",
                message="Memory space not found.",
                request_id=request_id,
            )
        return updated

    def _op_project_list(
        self, claims: DelegationClaims, req: ExecuteRequest
    ) -> tuple[int, dict[str, Any]]:
        inp = self._parse_input(ProjectListInput, req.input, req.request_id)
        space_id = req.resource.space_id or claims.space_id
        owner_did = self._resolve_owner_did(claims, req.resource)

        target_spaces: list[dict[str, Any]] = []
        if space_id:
            target_spaces = [
                self._require_space(
                    claims, req.resource, req.request_id, write_required=False
                )
            ]
        else:
            if not owner_did:
                raise GatewayContractError(
                    status_code=403,
                    code="PERMISSION_DENIED",
                    message="Owner MEMO DID is required.",
                    request_id=req.request_id,
                )
            if (
                resolve_or_sync_unified_link(
                    self.store,
                    claims,
                    owner_did=owner_did,
                    account_id=req.resource.account_id or claims.account_id,
                    ensure_legacy_space=(claims.actor_type in {"memo", "app"}),
                )
                is None
            ):
                return 200, {"items": [], "next_cursor": None}
            target_spaces = [
                self._hydrate_space(s)
                for s in self.store.list_spaces(
                    environment=self.config.environment,
                    owner_memo_did=owner_did,
                    platform=inp.platform,
                    agent_did=claims.agent_did if claims.actor_type == "agent" else None,
                    status="active",
                )
            ]

        scoped_project_ids = set(claims.project_ids) if claims.project_ids else None
        items: list[dict[str, Any]] = []
        for space in target_spaces:
            tenant_store = self._tenant_store_for_namespace(space["_namespace"])
            space_pids = set(space["project_ids"])
            if inp.parent_project_id and inp.parent_project_id not in space_pids:
                if space_id:
                    raise GatewayContractError(
                        status_code=404,
                        code="PROJECT_PARENT_NOT_FOUND",
                        message="parent_project_id does not belong to this space.",
                        request_id=req.request_id,
                    )
                continue
            for proj in tenant_store.list_projects():
                pid = str(proj["project_id"])
                if pid not in space_pids:
                    continue
                if scoped_project_ids is not None and pid not in scoped_project_ids:
                    continue
                if (
                    inp.parent_project_id is not None
                    and proj.get("parent_project_id") != inp.parent_project_id
                ):
                    continue
                items.append(
                    {
                        "project_id": pid,
                        "space_id": space["space_id"],
                        "parent_project_id": proj.get("parent_project_id"),
                        "name": str(proj["name"]),
                        "description": str(proj.get("description", "")),
                        "status": "active",
                    }
                )

        limit = inp.limit or 20
        binding = canonical_sha256(
            {
                "op": "project.list",
                "space_id": space_id,
                "parent_project_id": inp.parent_project_id,
                "platform": inp.platform,
            }
        )
        offset = _decode_cursor(inp.cursor, binding, req.request_id)
        page_items = items[offset : offset + limit]
        next_cursor = (
            _encode_cursor(offset + limit, binding)
            if (offset + limit) < len(items)
            else None
        )
        return 200, {"items": page_items, "next_cursor": next_cursor}

    def _op_project_create(
        self, claims: DelegationClaims, req: ExecuteRequest
    ) -> tuple[int, dict[str, Any]]:
        inp = self._parse_input(ProjectCreateInput, req.input, req.request_id)
        space = self._require_space(
            claims, req.resource, req.request_id, write_required=True
        )

        name = inp.name.strip()
        if not name or name in {".", ".."} or "/" in name or "\\" in name:
            raise GatewayContractError(
                status_code=422,
                code="INVALID_PROJECT_NAME",
                message="Project names cannot be empty, '.' / '..', or contain path separators.",
                request_id=req.request_id,
            )

        parent_project_id = inp.parent_project_id or space["_root_project_id"]
        if parent_project_id not in set(space["project_ids"]):
            raise GatewayContractError(
                status_code=404,
                code="PROJECT_PARENT_NOT_FOUND",
                message="parent_project_id does not exist in this space.",
                request_id=req.request_id,
            )

        tenant_store = self._tenant_store_for_namespace(space["_namespace"])
        try:
            created = tenant_store.create_project(
                name=name,
                parent_project_id=parent_project_id,
                description=inp.description.strip(),
            )
        except KeyError as exc:
            raise GatewayContractError(
                status_code=404,
                code="PROJECT_PARENT_NOT_FOUND",
                message="Parent project not found.",
                request_id=req.request_id,
            ) from exc
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise GatewayContractError(
                status_code=409,
                code="PROJECT_NAME_ALREADY_EXISTS",
                message="A project with this name already exists under the selected parent.",
                request_id=req.request_id,
            ) from exc

        new_pid = str(created["project_id"])
        self.store.append_space_project(
            self.config.environment, space["space_id"], new_pid
        )
        return 201, {
            "project_id": new_pid,
            "space_id": space["space_id"],
            "parent_project_id": created.get("parent_project_id"),
            "name": str(created["name"]),
            "description": str(created.get("description", "")),
            "status": "active",
        }

    # --- 对账、回执与交付结果查询 ---

    def get_request_view(
        self, claims: DelegationClaims, request_id: str
    ) -> ExecutionView:
        row = self.store.get_request(request_id)
        if row is None or row["environment"] != self.config.environment:
            raise GatewayContractError(
                status_code=404,
                code="REQUEST_NOT_FOUND",
                message="Execution request not found.",
                request_id=claims.request_id,
            )
        if claims.actor_type != "service":
            actor = json.loads(row["actor_json"])
            if (
                claims.memo_did
                and actor.get("memo_did")
                and actor["memo_did"] != claims.memo_did
            ):
                raise GatewayContractError(
                    status_code=403,
                    code="PERMISSION_DENIED",
                    message="Not authorized to view this execution request.",
                    request_id=claims.request_id,
                )
        err_obj = json.loads(row["error_json"]) if row.get("error_json") else None
        return ExecutionView(
            request_id=row["request_id"],
            operation_id=row["operation_id"],
            provider_request_id=row.get("provider_request_id"),
            execution_status=row["execution_status"],
            job_id=row.get("job_id"),
            receipt_id=row.get("receipt_id"),
            receipt_revision=row.get("receipt_revision"),
            result_available=row.get("delivery_state") == "available"
            and (
                row.get("result_json") is not None
                or row.get("result_blob_path") is not None
            ),
            retryable=bool(row.get("retryable")),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            error=ExecutionViewError(
                code=str(err_obj["code"]),
                retryable=bool(err_obj.get("retryable", False)),
            )
            if err_obj
            else None,
        )

    def get_receipt_view(
        self, claims: DelegationClaims, receipt_id: str, revision: int | None
    ) -> VaultReceipt:
        receipt_dict = self.store.get_receipt(receipt_id, revision=revision)
        if receipt_dict is None:
            raise GatewayContractError(
                status_code=404,
                code="RECEIPT_NOT_FOUND",
                message="Receipt not found.",
                request_id=claims.request_id,
            )
        req_row = self.store.get_request(receipt_dict["request_id"])
        if req_row is None or req_row["environment"] != self.config.environment:
            raise GatewayContractError(
                status_code=404,
                code="RECEIPT_NOT_FOUND",
                message="Receipt not found in this environment.",
                request_id=claims.request_id,
            )
        return VaultReceipt.model_validate(receipt_dict)

    def get_delivery_result(
        self, claims: DelegationClaims, request_id: str
    ) -> tuple[bytes, str, dict[str, str]]:
        row = self.store.get_request(request_id)
        if row is None or row["environment"] != self.config.environment:
            raise GatewayContractError(
                status_code=404,
                code="RESULT_NOT_FOUND",
                message="Result not found for request_id.",
                request_id=claims.request_id,
            )

        actor = json.loads(row["actor_json"])
        resource = json.loads(row["resource_json"])
        if claims.actor_type != "service":
            if (
                claims.memo_did
                and actor.get("memo_did")
                and actor["memo_did"] != claims.memo_did
            ):
                raise GatewayContractError(
                    status_code=403,
                    code="DELIVERY_NOT_AUTHORIZED",
                    message="Caller is not authorized to retrieve this result.",
                    request_id=claims.request_id,
                )
            if (
                claims.actor_type == "agent"
                and actor.get("agent_did")
                and claims.agent_did != actor["agent_did"]
            ):
                raise GatewayContractError(
                    status_code=403,
                    code="DELIVERY_NOT_AUTHORIZED",
                    message="Agent identity does not match original request.",
                    request_id=claims.request_id,
                )

        # 交付前二次复核授权状态（若原请求依赖 grant_id，撤销/过期立即拦截，满足 T03/T08）
        grant_id = resource.get("grant_id") or claims.grant_id
        if grant_id:
            owner_did = resource.get("owner_memo_did") or actor.get("memo_did")
            space_id = resource.get("space_id") or claims.space_id
            space = (
                self.store.get_space(self.config.environment, space_id)
                if space_id
                else None
            )
            ns = space["_namespace"] if space else None
            if ns is None and owner_did:
                link = self.store.get_memo_did_link(self.config.environment, owner_did)
                ns = link["namespace"] if link else None
            if ns is not None:
                tenant_app = self._tenant_app_for_namespace(ns)
                raw_grant = _load_raw_grant(tenant_app, str(grant_id))
                if (
                    raw_grant is None
                    or raw_grant.get("revoked")
                    or raw_grant.get("status") in {"revoked", "expired"}
                ):
                    raise GatewayContractError(
                        status_code=403,
                        code="GRANT_REVOKED",
                        message="Associated memory grant has been revoked or expired.",
                        request_id=claims.request_id,
                    )

        if row.get("delivery_state") != "available":
            raise GatewayContractError(
                status_code=409,
                code="RESULT_NOT_READY",
                message="Execution result is not ready for delivery.",
                request_id=claims.request_id,
            )

        blob_path = row.get("result_blob_path")
        if blob_path:
            file_path = Path(str(blob_path))
            if not file_path.is_file():
                raise GatewayContractError(
                    status_code=404,
                    code="RESULT_NOT_FOUND",
                    message="Persisted delivery content is unavailable.",
                    request_id=claims.request_id,
                )
            body_bytes = file_path.read_bytes()
        elif row.get("result_json") is not None:
            result_obj = json.loads(row["result_json"])
            body_bytes = canonical_json_bytes(result_obj)
        else:
            raise GatewayContractError(
                status_code=409,
                code="RESULT_NOT_READY",
                message="Execution result is not ready for delivery.",
                request_id=claims.request_id,
            )

        media_type = row.get("result_media_type") or "application/json"
        headers: dict[str, str] = {
            "X-Content-SHA256": row.get("content_sha256") or sha256_hex(body_bytes),
            "X-Request-ID": request_id,
            "Cache-Control": "private, no-store",
        }
        if row.get("delivery_id"):
            headers["X-Delivery-ID"] = str(row["delivery_id"])
        if row.get("receipt_id"):
            headers["X-Vault-Receipt"] = str(row["receipt_id"])
        if row.get("result_filename"):
            encoded_name = quote(str(row["result_filename"]), safe="")
            headers["Content-Disposition"] = (
                f"attachment; filename*=UTF-8''{encoded_name}"
            )
        return body_bytes, media_type, headers
