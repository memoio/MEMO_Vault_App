"""Vault–Gateway v0.2 契约严格 Schema 定义（拒绝未声明字段）。"""

from __future__ import annotations

from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

T = TypeVar("T")

IdStr = Annotated[str, StringConstraints(min_length=1, max_length=128)]
ProjectIdStr = Annotated[str, StringConstraints(min_length=1, max_length=64)]
MemoryIdStr = Annotated[str, StringConstraints(min_length=1, max_length=256)]
EvidenceIdStr = Annotated[str, StringConstraints(min_length=1, max_length=256)]
UuidStr = Annotated[
    str,
    StringConstraints(
        pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
    ),
]
Sha256Str = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Hash32Str = Annotated[str, StringConstraints(pattern=r"^0x[0-9a-fA-F]{64}$")]
EthAddressStr = Annotated[str, StringConstraints(pattern=r"^0x[0-9a-fA-F]{40}$")]
UintStr = Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]*)$")]
RelationRevisionStr = Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]*)$")]
RevisionInt = Annotated[int, Field(ge=1, le=2_147_483_647)]
CursorStr = Annotated[str, StringConstraints(min_length=1, max_length=2048)]
DidStr = Annotated[str, StringConstraints(min_length=5, max_length=256)]

EnvironmentLiteral = Literal["local", "did-testnet", "mainnet"]
ActorTypeLiteral = Literal["memo", "agent", "app", "service"]
PhaseLiteral = Literal["authorize", "execute", "deliver", "reconcile"]
ExecutionStatusLiteral = Literal[
    "accepted", "running", "succeeded", "partial", "failed", "denied", "cancelled"
]
DeliveryStateLiteral = Literal["pending", "available", "partial", "withheld"]
HealthStatusLiteral = Literal["healthy", "degraded", "unavailable"]


class StrictModel(BaseModel):
    """遵循契约 2.1：严格拒绝 Schema 之外的未知字段。"""

    model_config = ConfigDict(extra="forbid")


class GatewayContractError(Exception):
    """契约统一错误异常，由路由层转换为标准 JSON 错误响应。"""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        retryable: bool = False,
        request_id: str | None = None,
        field_errors: list[dict[str, str]] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable
        self.request_id = request_id
        self.field_errors = field_errors

    def to_payload(self, fallback_request_id: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "request_id": self.request_id or fallback_request_id or "",
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.field_errors:
            payload["field_errors"] = self.field_errors
        return payload


class DelegationClaims(StrictModel):
    """Gateway 签发给 Vault 私有适配层的短期委托 JWT Claims。"""

    iss: str
    aud: str
    iat: int
    exp: int
    jti: UuidStr
    environment: EnvironmentLiteral
    chain_id: int
    actor_type: ActorTypeLiteral
    memo_did: DidStr | None
    agent_did: DidStr | None
    agent_relation_revision: RelationRevisionStr | None
    app_id: IdStr | None
    request_id: UuidStr
    attempt_id: UuidStr
    operation_id: str
    phase: PhaseLiteral
    owner_memo_did: DidStr | None
    account_id: IdStr | None = None
    verified_wallet: EthAddressStr | None = None
    verified_email: str | None = None
    space_id: IdStr | None
    project_ids: list[ProjectIdStr]
    grant_id: IdStr | None
    grant_revision: RevisionInt | None
    billing_authorization_id: IdStr | None
    method: str
    path: str
    body_sha256: Sha256Str | None


class ResourceRefs(StrictModel):
    owner_memo_did: DidStr | None = None
    account_id: IdStr | None = None
    space_id: IdStr | None = None
    project_id: ProjectIdStr | None = None
    project_ids: list[ProjectIdStr] | None = None
    grant_id: IdStr | None = None
    grant_revision: RevisionInt | None = None
    memory_id: MemoryIdStr | None = None
    evidence_id: EvidenceIdStr | None = None
    candidate_id: IdStr | None = None
    pack_id: IdStr | None = None
    draft_id: IdStr | None = None
    artifact_id: IdStr | None = None
    version_id: IdStr | None = None
    capture_request_id: IdStr | None = None
    batch_id: IdStr | None = None
    job_id: IdStr | None = None
    session_id: IdStr | None = None
    message_id: IdStr | None = None
    transfer_id: IdStr | None = None
    target_request_id: UuidStr | None = None


class ExecutionBilling(StrictModel):
    mode: Literal["free", "gateway_managed"]
    quote_id: IdStr | None
    order_id: IdStr | None
    authorization_id: IdStr | None


class AuthorizationRequest(StrictModel):
    contract_version: Literal["1"]
    request_id: UuidStr
    attempt_id: UuidStr
    parent_request_id: UuidStr | None
    operation_id: str
    request_fingerprint: Sha256Str
    resource: ResourceRefs
    input: dict[str, Any]


class ExecuteRequest(AuthorizationRequest):
    billing: ExecutionBilling


class MeterEvent(StrictModel):
    meter_event_id: IdStr
    attempt_id: UuidStr
    metric: str
    unit: str
    quantity: UintStr
    measurement: Literal["actual", "estimated"]
    source: Literal["vault", "gateway", "provider"]
    observed_at: str | None = None


class ProductDelivery(StrictModel):
    delivery_id: IdStr
    state: DeliveryStateLiteral
    result_ref: IdStr | None
    media_type: str | None
    content_sha256: Sha256Str | None
    byte_length: UintStr | None


class VaultReceipt(StrictModel):
    receipt_id: IdStr
    request_id: UuidStr
    provider_request_id: IdStr
    revision: RevisionInt
    operation_id: str
    occurred_at: str
    execution_status: ExecutionStatusLiteral
    delivery: ProductDelivery | None
    usage_complete: bool
    usage: list[MeterEvent]


class ExecutionErrorDetail(StrictModel):
    code: str
    message: str
    retryable: bool


class ExecutionResponse(StrictModel):
    contract_version: Literal["1"] = "1"
    request_id: UuidStr
    attempt_id: UuidStr
    provider_request_id: IdStr | None
    execution_status: ExecutionStatusLiteral
    job_id: IdStr | None
    result: Any | None
    error: ExecutionErrorDetail | None
    receipt: VaultReceipt | None


class ExecutionViewError(StrictModel):
    code: str
    retryable: bool


class ExecutionView(StrictModel):
    request_id: UuidStr
    operation_id: str
    provider_request_id: IdStr | None
    execution_status: ExecutionStatusLiteral
    job_id: IdStr | None
    receipt_id: IdStr | None
    receipt_revision: RevisionInt | None
    result_available: bool
    retryable: bool
    created_at: str
    updated_at: str
    error: ExecutionViewError | None


class HealthDependency(StrictModel):
    name: str
    status: HealthStatusLiteral


class HealthResponse(StrictModel):
    service_id: Literal["vault"] = "vault"
    contract_version: Literal["1"] = "1"
    service_version: str
    status: HealthStatusLiteral
    ready: bool
    checked_at: str
    dependencies: list[HealthDependency]


class OperationLimits(StrictModel):
    max_request_bytes: UintStr
    max_result_bytes: UintStr
    max_projects: int | None = None
    requests_per_minute: int | None = None


class OperationMeterSpec(StrictModel):
    metric: str
    unit: str
    measurement: Literal["actual", "estimated"]


class PricingSuggestion(StrictModel):
    mode: Literal["free", "per_call", "per_usage", "fixed"]
    metric: str | None = None
    unit: str | None = None


class OperationCapability(StrictModel):
    operation_id: str
    schema_version: Literal["1"] = "1"
    input_schema_id: str
    result_schema_id: str
    enabled: bool
    modes: list[Literal["sync", "async", "stream"]]
    protocols: list[Literal["http", "mcp"]]
    allowed_actor_types: list[ActorTypeLiteral]
    requires_product_grant: bool
    requires_project_scope: bool
    limits: OperationLimits
    meters: list[OperationMeterSpec]
    pricing_suggestion: PricingSuggestion | None = None


class ServiceCapabilities(StrictModel):
    service_id: Literal["vault"] = "vault"
    contract_version: Literal["1"] = "1"
    service_version: str
    catalog_revision: RevisionInt
    operations: list[OperationCapability]


class QuoteQuantity(StrictModel):
    metric: str
    unit: str
    quantity: UintStr
    measurement: Literal["actual", "estimated"]


class QuoteMaxQuantity(StrictModel):
    metric: str
    quantity: UintStr


class QuoteBasis(StrictModel):
    resource_fingerprint: Sha256Str
    quantities: list[QuoteQuantity]
    max_quantities: list[QuoteMaxQuantity] | None = None


class AuthorizationDecision(StrictModel):
    request_id: UuidStr
    allowed: bool
    reason_code: str | None
    resource: ResourceRefs | None
    valid_until: str | None
    quote_basis: QuoteBasis | None


# --- P0-A 空间与项目业务输入/输出 Schema ---


class SpaceModel(StrictModel):
    space_id: IdStr
    owner_memo_did: DidStr
    client_space_key: str
    platform: str
    display_name: str
    description: str
    agent_did: DidStr | None
    project_ids: list[ProjectIdStr]
    revision: RevisionInt
    status: Literal["active", "archived"]
    created_at: str
    updated_at: str


class ProjectModel(StrictModel):
    project_id: ProjectIdStr
    space_id: IdStr
    parent_project_id: ProjectIdStr | None
    name: str
    description: str
    status: Literal["active", "archived"] = "active"


class PageModel(StrictModel, Generic[T]):
    items: list[T]
    next_cursor: CursorStr | None


class SpaceListInput(StrictModel):
    platform: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = (
        None
    )
    agent_did: DidStr | None = None
    status: Literal["active", "archived"] | None = None
    cursor: CursorStr | None = None
    limit: Annotated[int, Field(ge=1, le=100)] | None = None


class SpaceEnsureInput(StrictModel):
    platform: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    display_name: Annotated[str, StringConstraints(min_length=1, max_length=80)]
    client_space_key: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    agent_did: DidStr | None = None
    description: Annotated[str, StringConstraints(max_length=500)] = ""


class SpaceUpdateInput(StrictModel):
    revision: RevisionInt
    display_name: (
        Annotated[str, StringConstraints(min_length=1, max_length=80)] | None
    ) = None
    description: Annotated[str, StringConstraints(max_length=500)] | None = None
    agent_did: DidStr | None = None
    status: Literal["active", "archived"] | None = None


class ProjectListInput(StrictModel):
    parent_project_id: ProjectIdStr | None = None
    cursor: CursorStr | None = None
    limit: Annotated[int, Field(ge=1, le=100)] | None = None
    platform: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = (
        None
    )


class ProjectCreateInput(StrictModel):
    name: Annotated[str, StringConstraints(min_length=1, max_length=80)]
    description: Annotated[str, StringConstraints(max_length=500)] = ""
    parent_project_id: ProjectIdStr | None = None
