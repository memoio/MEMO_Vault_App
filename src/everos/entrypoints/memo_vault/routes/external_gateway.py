"""External-only HTTP operations; never expose owner or core API routes here."""

from __future__ import annotations

import base64
import json
import time
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from everos.infra.memo_vault_gateway import RepositoryDeniedError
from everos.service.memo_vault_export_contracts import GatewayError

from .. import contract_payment
from ..binance_web3_client import (
    BinanceWeb3PaymentClient,
    PaymentGatewayError,
)
from ..gateway_contracts import (
    ContextRequest,
    DeliverPackRequest,
    EvidenceRequest,
    GetRequest,
    SearchRequest,
)

router = APIRouter(prefix="/external", tags=["vault-gateway"])

_PAYMENT_FIELDS = ("payment_signature", "tx_hash", "order_id", "payer_address")


def token_from(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer mv_") or len(auth) > 256:
        raise HTTPException(
            401, detail={"code": "ACCESS_DENIED", "message": "access denied"}
        )
    return auth[7:]


def _extract_payment_args(
    request: Request, raw_body: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, str | None]]:
    clean_body = {k: v for k, v in raw_body.items() if k not in _PAYMENT_FIELDS}
    header_sig = (
        request.headers.get("payment-signature")
        or request.headers.get("x-payment")
        or ""
    ).strip()
    body_sig = str(raw_body.get("payment_signature") or "").strip()
    payment_args: dict[str, str | None] = {
        "payment_signature": body_sig or header_sig or None,
        "tx_hash": str(raw_body.get("tx_hash") or "").strip() or None,
        "order_id": str(raw_body.get("order_id") or "").strip() or None,
        "payer_address": str(raw_body.get("payer_address") or "").strip() or None,
    }
    return clean_body, payment_args


async def invoke(
    request: Request,
    operation: str,
    body: dict[str, Any],
    *,
    payment_args: dict[str, str | None] | None = None,
) -> dict[str, Any] | JSONResponse:
    token = token_from(request)
    transport = "mcp" if request.headers.get("x-vault-client") == "mcp" else "api"
    service = request.app.state.gateway_service
    repo = request.app.state.gateway_repository
    pay_client = BinanceWeb3PaymentClient()
    pay = payment_args or {}

    needs_mcp_payment = (
        pay_client.require_mcp_delivery_payment()
        and operation in pay_client.paid_mcp_operations()
    )
    if not needs_mcp_payment:
        try:
            return await service.call(token, operation, body, transport=transport)
        except GatewayError as exc:
            raise HTTPException(
                exc.status_code, detail={"code": exc.code, "message": str(exc)}
            ) from exc

    # Step 1: Validate access permission & source availability BEFORE charging (if invalid -> deny without fee)
    try:
        prechecked = await service.precheck_paid_operation(token, operation, body)
    except GatewayError as exc:
        raise HTTPException(
            exc.status_code, detail={"code": exc.code, "message": str(exc)}
        ) from exc

    grant = prechecked["grant"]
    if repo.has_prepaid_billing(grant["id"]):
        if contract_payment.enabled():
            raise HTTPException(
                409,
                detail={
                    "code": "LEGACY_PAYMENT_REVIEW",
                    "message": "该授权已有旧支付记录，请核对历史付款后再切换合约付款。",
                },
            )
        try:
            return await service.call(token, operation, body, transport=transport)
        except GatewayError as exc:
            raise HTTPException(
                exc.status_code, detail={"code": exc.code, "message": str(exc)}
            ) from exc

    unit_price, currency = service.billing_pricing()
    amount_usdc = pay_client.calculate_pack_fee(
        int(prechecked["estimated_tokens"]), unit_price
    )
    if amount_usdc <= 0:
        try:
            return await service.call(token, operation, body, transport=transport)
        except GatewayError as exc:
            raise HTTPException(
                exc.status_code, detail={"code": exc.code, "message": str(exc)}
            ) from exc

    # Step 2: Check for an already-settled unconsumed order on this grant (Idempotent Retry without double charge!)
    settled_order = repo.find_settled_mcp_order(grant["id"], operation)
    if (
        contract_payment.enabled()
        and settled_order is not None
        and not json.loads(settled_order["requirements_json"]).get("memoContract")
    ):
        raise HTTPException(
            409,
            detail={
                "code": "LEGACY_PAYMENT_REVIEW",
                "message": "此订单已按旧支付路线结算，请先核对历史付款，避免重复扣费。",
            },
        )

    if settled_order is None:
        resource_path = str(request.url.path)
        pcfg = pay_client.pricing_config()
        ns_list = body.get("project_ids") or grant.get("project_ids") or []
        order = repo.find_or_create_mcp_order(
            order_id=None,
            grant_id=grant["id"],
            grant_subject=str(grant.get("subject") or ""),
            namespace=",".join(str(x) for x in ns_list),
            operation=operation,
            estimated_tokens=int(prechecked["estimated_tokens"]),
            item_count=int(prechecked["item_count"]),
            unit_price_per_1k=unit_price,
            amount_usdc=amount_usdc,
            currency=currency,
            is_sandbox=pay_client.sandbox_mode,
            requested_order_id=pay.get("order_id"),
            requirements_builder=lambda oid: pay_client.build_x402_mcp_requirements(
                order_id=oid,
                grant_id=grant["id"],
                resource_path=resource_path,
                estimated_tokens=int(prechecked["estimated_tokens"]),
                item_count=int(prechecked["item_count"]),
                unit_price_per_1k=unit_price,
                amount_usdc=amount_usdc,
                currency=currency,
            ),
        )
        if contract_payment.enabled():
            requirements = json.loads(order["requirements_json"])
            quotation = requirements.get("memoContract")
            expired = (
                quotation is not None and quotation["order"]["deadline"] < time.time()
            )
            if (quotation is None and pay.get("payer_address")) or (
                expired and not pay.get("tx_hash")
            ):
                try:
                    payer = quotation["payer"] if quotation else pay["payer_address"]
                    quotation = await contract_payment.quote(
                        "pack", payer, previous=quotation
                    )
                    if (
                        currency != "USDT"
                        or Decimal(quotation["amount"])
                        != Decimal(str(order["amount_usdc"])) * 10**18
                    ):
                        raise ValueError(
                            "Vault price must equal the configured contract fee in USDT"
                        )
                    requirements = repo.bind_contract_quote(order["id"], quotation)
                    order = repo.get_payment_order(order["id"])
                except (ValueError, KeyError, TimeoutError) as exc:
                    raise HTTPException(
                        503,
                        detail={"code": "CONTRACT_QUOTE_FAILED", "message": str(exc)},
                    ) from exc
            if quotation is None:
                return JSONResponse(
                    status_code=402,
                    content={
                        "detail": {
                            "code": "PAYMENT_REQUIRED",
                            "order_id": order["id"],
                            "mode": "memo_contract",
                            "message": "请提供 payer_address 获取绑定钱包的合约付款账单。",
                        }
                    },
                )
        if order.get("status") == "settled":
            settled_order = order
        elif not pay.get("payment_signature") and not pay.get("tx_hash"):
            # Step 3: Return standard HTTP 402 x402 payment requirements for this delivery
            requirements = json.loads(order["requirements_json"])
            amount_usdc = float(order["amount_usdc"])
            currency = str(order["currency"])
            encoded_reqs = base64.b64encode(
                json.dumps(requirements, separators=(",", ":")).encode("utf-8")
            ).decode("ascii")
            return JSONResponse(
                status_code=402,
                headers={
                    "PAYMENT-REQUIRED": encoded_reqs,
                    "Cache-Control": "no-store",
                },
                content={
                    "detail": {
                        "code": "PAYMENT_REQUIRED",
                        "message": (
                            f"访问有效，本次记忆服务按次收费 {amount_usdc:.6f} {currency}，"
                            f"需通过 Agentic Wallet 支付并验证 Agent ID。"
                            if pcfg["pricing_mode"] == "per_call"
                            else f"访问有效，本次记忆服务共 {prechecked['estimated_tokens']} Tokens，"
                            f"需通过 Agentic Wallet 支付 {amount_usdc:.6f} {currency} 并验证 Agent ID。"
                        ),
                        "order_id": order["id"],
                        "pricing_mode": pcfg["pricing_mode"],
                        "estimated_tokens": int(prechecked["estimated_tokens"]),
                        "item_count": int(prechecked["item_count"]),
                        "unit_price_per_1k": unit_price,
                        "amount_usdc": amount_usdc,
                        "currency": currency,
                        "payee_address": requirements.get("memoContract", {}).get(
                            "contract", pay_client.payee_address
                        ),
                        "chain_id": requirements.get("memoContract", {}).get(
                            "chainId", 56
                        ),
                        "token_contract": requirements["accepts"][0]["asset"],
                        "require_agent_id": True
                        if requirements.get("memoContract")
                        else pay_client.require_agent_id(),
                        "sandbox_mode": False
                        if requirements.get("memoContract")
                        else pay_client.sandbox_mode,
                        "payment_requirements": requirements,
                    }
                },
            )
        else:
            # Step 4: Verify payment + Agent ID (.ai) BEFORE settling, then record payer_wallet & Agent ID
            raw_tx = pay.get("tx_hash") or ""
            if raw_tx and repo.is_tx_hash_claimed(raw_tx, exclude_order_id=order["id"]):
                raise HTTPException(
                    409,
                    detail={
                        "code": "TX_ALREADY_CLAIMED",
                        "message": "该笔链上交易哈希已被其他订单核销使用，拒绝交付。",
                    },
                )
            try:
                settlement = await pay_client.verify_and_settle_mcp_payment(
                    order=order,
                    payment_signature=pay.get("payment_signature"),
                    tx_hash=pay.get("tx_hash"),
                    payer_address=pay.get("payer_address"),
                )
                if settlement.get("tx_hash") and repo.is_tx_hash_claimed(
                    settlement["tx_hash"], exclude_order_id=order["id"]
                ):
                    raise HTTPException(
                        409,
                        detail={
                            "code": "TX_ALREADY_CLAIMED",
                            "message": "该笔结算交易哈希已被使用，拒绝重复交付。",
                        },
                    )
                settled_order = repo.settle_qr_payment_order(
                    order["id"],
                    payer_wallet=settlement["payer_wallet"],
                    agent_id_name=settlement["agent_id_name"],
                    tx_hash=settlement["tx_hash"],
                    is_sandbox=bool(settlement["sandbox_mode"]),
                )
            except PaymentGatewayError as exc:
                raise HTTPException(
                    exc.status_code,
                    detail={"code": exc.code, "message": str(exc)},
                ) from exc
            except RepositoryDeniedError as exc:
                raise HTTPException(
                    409,
                    detail={"code": "ORDER_CONFLICT", "message": str(exc)},
                ) from exc

    # Step 5: Re-verify permissions & execute memory delivery (with idempotent order preservation on failure!)
    try:
        result = await service.call(
            token,
            operation,
            body,
            transport=transport,
            settled_order=settled_order,
        )
        result["payment_settlement"] = {
            "order_id": settled_order["id"],
            "payer_wallet": settled_order.get("payer_wallet", ""),
            "agent_id": settled_order.get("agent_id_name", ""),
            "amount_usdc": float(settled_order.get("amount_usdc", 0.0)),
            "currency": settled_order.get("currency", "USDC"),
            "tx_hash": settled_order.get("tx_hash", ""),
            "sandbox_mode": bool(settled_order.get("is_sandbox")),
        }
        return result
    except GatewayError as exc:
        if (
            exc.code in {"BACKEND_UNAVAILABLE", "RATE_LIMITED"}
            or exc.status_code >= 500
        ):
            raise HTTPException(
                exc.status_code,
                detail={
                    "code": "DELIVERY_RETRYABLE",
                    "reason": exc.code,
                    "order_id": settled_order["id"],
                    "tx_hash": settled_order.get("tx_hash", ""),
                    "payment_status": "settled",
                    "message": (
                        "支付及 Agent ID 已核验入账，但当前服务执行暂时失败；"
                        "原订单已保留（无需重复付款），请直接幂等重试。"
                    ),
                },
            ) from exc
        repo.mark_mcp_order_undelivered(settled_order["id"], reason=exc.code)
        raise HTTPException(
            exc.status_code,
            detail={
                "code": "DELIVERY_DENIED_AFTER_PAYMENT",
                "reason": exc.code,
                "order_id": settled_order["id"],
                "tx_hash": settled_order.get("tx_hash", ""),
                "payment_status": "settled_undelivered",
                "message": (
                    "复核权限未通过，拒绝交付；原支付订单已转入待核对处置状态，请勿重复支付。"
                ),
            },
        ) from exc


@router.get("/capabilities")
async def capabilities(request: Request):
    async def healthy() -> bool:
        return (await request.app.state.everos_adapter.health()).reachable

    try:
        transport = "mcp" if request.headers.get("x-vault-client") == "mcp" else "api"
        return await request.app.state.gateway_service.discover(
            token_from(request), healthy, transport=transport
        )
    except GatewayError as exc:
        raise HTTPException(
            exc.status_code, detail={"code": exc.code, "message": str(exc)}
        ) from exc


@router.post("/memories/search")
async def search(body: SearchRequest, request: Request):
    return await invoke(request, "search_memory", body.model_dump(exclude_none=True))


@router.post("/memories/get")
async def get_memory(body: GetRequest, request: Request):
    return await invoke(request, "get_memory", body.model_dump(exclude_none=True))


@router.post("/evidence/get")
async def get_evidence(body: EvidenceRequest, request: Request):
    return await invoke(request, "get_evidence", body.model_dump(exclude_none=True))


@router.post("/context/build")
async def build_context(body: ContextRequest, request: Request):
    raw = body.model_dump(exclude_none=True)
    clean_body, pay_args = _extract_payment_args(request, raw)
    return await invoke(request, "build_context", clean_body, payment_args=pay_args)


@router.get("/packs/{pack_id}")
async def pack_info(pack_id: str, request: Request):
    result = await invoke(request, "get_pack_info", {"pack_id": pack_id})
    if isinstance(result, JSONResponse):
        return result
    pay_client = BinanceWeb3PaymentClient()
    if pay_client.require_mcp_delivery_payment() and (
        "read_memory_pack" in pay_client.paid_mcp_operations()
    ):
        service = request.app.state.gateway_service
        unit_price, currency = service.billing_pricing()
        est_tokens = int(result["data"].get("estimated_tokens") or 0)
        result["data"]["payment_info"] = {
            "payment_required": True,
            "estimated_tokens": est_tokens,
            "unit_price_per_1k": unit_price,
            "amount_usdc": pay_client.calculate_pack_fee(est_tokens, unit_price),
            "currency": currency,
            "payee_address": pay_client.payee_address,
            "chain_id": 56,
            "token_contract": pay_client.pricing_config()["token_contract"],
            "require_agent_id": pay_client.require_agent_id(),
            "sandbox_mode": pay_client.sandbox_mode,
        }
        if contract_payment.enabled():
            try:
                cfg = contract_payment.config("pack")
                details = await contract_payment.bridge("inspect", **cfg)
                result["data"]["payment_info"].update(
                    {
                        "mode": "memo_contract",
                        "payment_contract": cfg["contract"],
                        "payee_address": cfg["contract"],
                        "require_agent_id": True,
                        "token_contract": details["token"],
                        "amount_usdc": float(Decimal(details["amount"]) / 10**18),
                        "sandbox_mode": False,
                    }
                )
            except (ValueError, KeyError, TimeoutError) as exc:
                raise HTTPException(
                    503, detail={"code": "CONTRACT_QUOTE_FAILED", "message": str(exc)}
                ) from exc
    return result


@router.post("/packs/{pack_id}/deliver")
async def deliver(pack_id: str, request: Request):
    raw_bytes = await request.body()
    raw_dict: dict[str, Any] = {}
    if raw_bytes and raw_bytes.strip():
        try:
            parsed = DeliverPackRequest.model_validate_json(raw_bytes)
            raw_dict = parsed.model_dump(exclude_none=True)
        except ValidationError as exc:
            raise HTTPException(
                422,
                detail={
                    "code": "INVALID_ARGUMENTS",
                    "message": "Invalid delivery request.",
                },
            ) from exc

    _, pay_args = _extract_payment_args(request, raw_dict)
    result = await invoke(
        request, "read_memory_pack", {"pack_id": pack_id}, payment_args=pay_args
    )
    if isinstance(result, JSONResponse):
        return result
    media_type = (
        "application/json"
        if result["data"]["format"] == "vault-memory/1"
        else "text/markdown"
    )
    headers = {
        "X-Content-SHA256": result["content_sha256"],
        "X-Vault-Receipt": result["receipt_id"],
        "X-Request-ID": result["request_id"],
        "Cache-Control": "no-store",
    }
    if result.get("payment_settlement"):
        headers["PAYMENT-RESPONSE"] = base64.b64encode(
            json.dumps(result["payment_settlement"], separators=(",", ":")).encode(
                "utf-8"
            )
        ).decode("ascii")
    return Response(
        result["artifact"],
        media_type=media_type,
        headers=headers,
    )
