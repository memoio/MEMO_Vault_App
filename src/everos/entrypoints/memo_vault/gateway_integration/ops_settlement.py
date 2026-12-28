"""P1 收费阶段服务方结算回执关联操作（settlement.record）。"""

from __future__ import annotations

import json
import uuid
from typing import Any, Literal

from pydantic import ValidationError

from .canonical import utc_now_rfc3339
from .schemas import (
    DelegationClaims,
    DidStr,
    EthAddressStr,
    GatewayContractError,
    Hash32Str,
    IdStr,
    StrictModel,
    UintStr,
    UuidStr,
)
from .store import GatewayIntegrationStore


class CurrencyModel(StrictModel):
    asset_id: str
    symbol: str
    chain_id: int | None
    token_contract: EthAddressStr | None
    decimals: int


class SettlementReceiptModel(StrictModel):
    settlement_id: IdStr
    order_id: IdStr
    request_id: UuidStr
    service_id: str
    payer_memo_did: DidStr
    payer_address: EthAddressStr | None
    payee_address: EthAddressStr | None
    currency: CurrencyModel
    amount_atomic: UintStr
    direction: Literal["payment", "refund"]
    payment_method: str
    payment_event_id: IdStr
    tx_hash: Hash32Str | None
    finalized_block: UintStr | None
    status: Literal["pending", "confirmed", "failed"]
    original_settlement_id: IdStr | None
    settled_at: str | None


class SettlementRecordInput(StrictModel):
    settlement: SettlementReceiptModel
    quote_id: IdStr
    product_receipt_id: IdStr | None = None


def op_settlement_record(
    store: GatewayIntegrationStore,
    *,
    claims: DelegationClaims,
    target_request_id: str | None,
    request_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """按 Gateway settlement_id 幂等关联本地服务方结算凭证。"""
    if claims.actor_type != "service":
        raise GatewayContractError(
            status_code=403,
            code="PERMISSION_DENIED",
            message="settlement.record requires Gateway service delegation.",
            request_id=request_id,
        )
    try:
        inp = SettlementRecordInput.model_validate(raw_input)
    except ValidationError as exc:
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message="Invalid settlement.record input payload.",
            request_id=request_id,
        ) from exc

    settlement = inp.settlement
    if settlement.service_id != "vault":
        raise GatewayContractError(
            status_code=403,
            code="PERMISSION_DENIED",
            message="Settlement service_id must be 'vault'.",
            request_id=request_id,
        )
    if settlement.status != "confirmed":
        raise GatewayContractError(
            status_code=409,
            code="SETTLEMENT_NOT_CONFIRMED",
            message="Settlement must be confirmed before recording.",
            request_id=request_id,
        )
    if target_request_id and settlement.request_id != target_request_id:
        raise GatewayContractError(
            status_code=409,
            code="SETTLEMENT_ORDER_MISMATCH",
            message="Settlement request_id does not match target_request_id.",
            request_id=request_id,
        )

    orig_req = store.get_request(settlement.request_id)
    if orig_req is None:
        raise GatewayContractError(
            status_code=404,
            code="ORDER_NOT_FOUND",
            message="Original Vault execution request was not found.",
            request_id=request_id,
        )
    if orig_req.get("order_id") and orig_req["order_id"] != settlement.order_id:
        raise GatewayContractError(
            status_code=409,
            code="SETTLEMENT_ORDER_MISMATCH",
            message="Settlement order_id does not match recorded order_id.",
            request_id=request_id,
        )

    now_iso = utc_now_rfc3339()
    with store.root_store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            "SELECT * FROM gateway_settlement_links WHERE gateway_settlement_id = ?",
            (settlement.settlement_id,),
        ).fetchone()
        if existing is not None:
            if str(existing["order_id"]) != settlement.order_id:
                raise GatewayContractError(
                    status_code=409,
                    code="SETTLEMENT_ORDER_MISMATCH",
                    message="gateway_settlement_id already linked to another order.",
                    request_id=request_id,
                )
            return (
                200,
                {
                    "gateway_settlement_id": settlement.settlement_id,
                    "order_id": settlement.order_id,
                    "provider_settlement_id": str(existing["provider_settlement_id"]),
                    "status": "already_recorded",
                    "recorded_at": str(existing["recorded_at"]),
                },
                [],
            )

        provider_settlement_id = f"vps_{uuid.uuid4().hex[:16]}"
        db.execute(
            """INSERT INTO gateway_settlement_links
               (gateway_settlement_id, order_id, target_request_id, provider_settlement_id, payload_json, recorded_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                settlement.settlement_id,
                settlement.order_id,
                settlement.request_id,
                provider_settlement_id,
                json.dumps(inp.model_dump(), ensure_ascii=False, separators=(",", ":")),
                now_iso,
            ),
        )

    return (
        200,
        {
            "gateway_settlement_id": settlement.settlement_id,
            "order_id": settlement.order_id,
            "provider_settlement_id": provider_settlement_id,
            "status": "recorded",
            "recorded_at": now_iso,
        },
        [],
    )
