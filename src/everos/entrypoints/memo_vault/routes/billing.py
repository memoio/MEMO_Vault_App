"""Owner-only MCP Memory Pack usage, billing query, and pre-grant Web3 payment routes."""

from __future__ import annotations

import hashlib
import math
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from everos.infra.memo_vault_gateway import RepositoryDeniedError
from everos.service.memo_vault_gateway import GatewayService

from ..binance_web3_client import (
    BSC_USDC_CONTRACT,
    DEFAULT_SANDBOX_PAYEE,
    TX_HASH_RE,
    BinanceWeb3PaymentClient,
    PaymentGatewayError,
    is_valid_evm_address,
)
from ..qr_svg import generate_qr_svg_data_url
from .grants import require_owner

router = APIRouter(
    prefix="/billing",
    dependencies=[Depends(require_owner)],
    tags=["vault-billing"],
)


class PreparePaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_id: str = Field(min_length=32, max_length=32)
    payer_address: str = Field(min_length=42, max_length=42)


class SettlePaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(min_length=8, max_length=64)
    payer_address: str = Field(min_length=42, max_length=42)
    signature: str = Field(min_length=10, max_length=2048)
    payment_payload: dict[str, Any] | None = None


class PrepareQrPaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_id: str = Field(min_length=32, max_length=32)


class CheckQrPaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(min_length=4, max_length=64)
    tx_hash: str | None = Field(default=None, max_length=128)
    simulate_sandbox: bool = False


class SimX402QuoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    grant_id: str = Field(min_length=4, max_length=64)
    operation: str = Field(default="build_context", max_length=64)
    project_id: str | None = Field(default=None, max_length=128)
    query: str | None = Field(default=None, max_length=500)


class SimX402ExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(min_length=4, max_length=64)
    scenario: Literal[
        "ok",
        "service_retry",
        "retry_deliver",
        "revoked_after_pay",
        "identity_failed",
        "payment_failed",
        "cancel",
    ]
    query: str | None = Field(default=None, max_length=500)


def _normalize_date_bound(raw: str | None, *, is_end: bool) -> str | None:
    if not raw or not raw.strip():
        return None
    value = raw.strip()
    try:
        if len(value) == 10 and value[4] == "-" and value[7] == "-":
            dt = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            if is_end:
                dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
            return dt.isoformat()
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
    except ValueError as exc:
        raise HTTPException(
            422,
            detail={
                "code": "INVALID_DATE_FILTER",
                "message": f"Invalid date parameter: {value}",
            },
        ) from exc


@router.get("/wallet-status")
async def get_wallet_status(
    address: str = Query(..., min_length=42, max_length=42),
):
    client = BinanceWeb3PaymentClient()
    try:
        status = await client.get_wallet_status(address)
    except PaymentGatewayError as exc:
        raise HTTPException(
            exc.status_code, detail={"code": exc.code, "message": str(exc)}
        ) from exc
    return {"data": status}


@router.post("/pay/prepare")
async def prepare_pack_payment(body: PreparePaymentRequest, request: Request):
    repo = request.app.state.gateway_repository
    try:
        draft_info = repo.draft(body.draft_id)
    except RepositoryDeniedError as exc:
        raise HTTPException(
            404,
            detail={
                "code": "DRAFT_EXPIRED",
                "message": "Pack 草稿已过期或不存在，请返回导出中心重新发起授权。",
            },
        ) from exc

    client = BinanceWeb3PaymentClient()
    try:
        wallet_status = await client.get_wallet_status(body.payer_address)
    except PaymentGatewayError as exc:
        raise HTTPException(
            exc.status_code, detail={"code": exc.code, "message": str(exc)}
        ) from exc

    manifest = draft_info["manifest"]
    estimated_tokens = int(manifest.get("estimated_tokens", 0))
    item_count = len(manifest.get("members") or {})
    unit_price, currency = GatewayService.billing_pricing()
    amount_usdc = client.calculate_pack_fee(estimated_tokens, unit_price)

    if not wallet_status["sandbox_mode"] and wallet_status["usdc_balance"] < amount_usdc:
        raise HTTPException(
            402,
            detail={
                "code": "INSUFFICIENT_USDC_BALANCE",
                "message": (
                    f"当前钱包 BNB Chain USDC 余额不足（当前 {wallet_status['usdc_balance']} {currency}，"
                    f"需支付 {amount_usdc} {currency}）。"
                ),
            },
        )

    order_id = f"ord_{uuid.uuid4().hex[:20]}"
    requirements = client.build_payment_requirements(
        order_id=order_id,
        draft_id=body.draft_id,
        amount_usdc=amount_usdc,
        currency=currency,
        payer_address=wallet_status["address"],
        estimated_tokens=estimated_tokens,
    )
    repo.create_payment_order(
        order_id=order_id,
        draft_id=body.draft_id,
        payer_wallet=wallet_status["address"],
        agent_id_name=str(wallet_status.get("agent_id_name", "")),
        estimated_tokens=estimated_tokens,
        item_count=item_count,
        unit_price_per_1k=unit_price,
        amount_usdc=amount_usdc,
        currency=currency,
        is_sandbox=bool(wallet_status["sandbox_mode"]),
        requirements=requirements,
    )
    return {
        "data": {
            "order_id": order_id,
            "draft_id": body.draft_id,
            "estimated_tokens": estimated_tokens,
            "item_count": item_count,
            "unit_price_per_1k": unit_price,
            "amount_usdc": amount_usdc,
            "currency": currency,
            "sandbox_mode": bool(wallet_status["sandbox_mode"]),
            "wallet_status": wallet_status,
            "payment_requirements": requirements,
        }
    }


@router.post("/pay/settle")
async def settle_pack_payment(body: SettlePaymentRequest, request: Request):
    repo = request.app.state.gateway_repository
    order = repo.get_payment_order(body.order_id)
    if order is None:
        raise HTTPException(
            404,
            detail={"code": "ORDER_NOT_FOUND", "message": "未找到对应的支付订单。"},
        )
    if order["payer_wallet"].lower() != body.payer_address.strip().lower():
        raise HTTPException(
            403,
            detail={"code": "WALLET_MISMATCH", "message": "签名钱包地址与订单不一致。"},
        )
    if order["status"] == "bound":
        raise HTTPException(
            409,
            detail={"code": "ORDER_ALREADY_USED", "message": "该笔支付已绑定授权凭证。"},
        )
    if order["status"] == "settled":
        return {
            "data": {
                "order_id": order["id"],
                "status": "settled",
                "tx_hash": order["tx_hash"],
                "amount_usdc": order["amount_usdc"],
                "currency": order["currency"],
                "sandbox_mode": bool(order["is_sandbox"]),
            }
        }

    client = BinanceWeb3PaymentClient()
    try:
        settlement = await client.verify_and_settle(
            order=order,
            signature=body.signature,
            payment_payload=body.payment_payload,
        )
        updated = repo.mark_payment_order_settled(
            order["id"],
            tx_hash=settlement["tx_hash"],
            is_sandbox=bool(settlement["sandbox_mode"]),
        )
    except PaymentGatewayError as exc:
        raise HTTPException(
            exc.status_code, detail={"code": exc.code, "message": str(exc)}
        ) from exc
    except RepositoryDeniedError as exc:
        raise HTTPException(
            409, detail={"code": "ORDER_CONFLICT", "message": str(exc)}
        ) from exc

    return {
        "data": {
            "order_id": updated["id"],
            "status": "settled",
            "tx_hash": updated["tx_hash"],
            "amount_usdc": updated["amount_usdc"],
            "currency": updated["currency"],
            "sandbox_mode": bool(updated["is_sandbox"]),
        }
    }


@router.post("/pay/prepare-qr")
async def prepare_qr_pack_payment(body: PrepareQrPaymentRequest, request: Request):
    repo = request.app.state.gateway_repository
    try:
        draft_info = repo.draft(body.draft_id)
    except RepositoryDeniedError as exc:
        raise HTTPException(
            404,
            detail={
                "code": "DRAFT_EXPIRED",
                "message": "Pack 草稿已过期或不存在，请返回导出中心重新发起授权。",
            },
        ) from exc

    client = BinanceWeb3PaymentClient()
    if not client.sandbox_mode and (
        not is_valid_evm_address(client.payee_address)
        or client.payee_address == DEFAULT_SANDBOX_PAYEE
    ):
        raise HTTPException(
            503,
            detail={
                "code": "PAYEE_ADDRESS_MISSING",
                "message": "尚未配置平台收款钱包地址（MEMO_VAULT_PAYEE_ADDRESS）。",
            },
        )

    existing = repo.find_pending_qr_order(body.draft_id)
    if existing is not None:
        order = existing
    else:
        manifest = draft_info["manifest"]
        estimated_tokens = int(manifest.get("estimated_tokens", 0))
        item_count = len(manifest.get("members") or {})
        unit_price, currency = GatewayService.billing_pricing()
        base_amount = client.calculate_pack_fee(estimated_tokens, unit_price)
        amount_usdc = client.allocate_unique_qr_amount(
            base_amount, repo.active_pending_amounts()
        )
        start_block = await client.get_latest_bsc_block()
        order_id = f"ord_{uuid.uuid4().hex[:20]}"
        order = repo.create_payment_order(
            order_id=order_id,
            draft_id=body.draft_id,
            payer_wallet="",
            agent_id_name="",
            estimated_tokens=estimated_tokens,
            item_count=item_count,
            unit_price_per_1k=unit_price,
            amount_usdc=amount_usdc,
            currency=currency,
            is_sandbox=client.sandbox_mode,
            start_block=start_block,
            requirements={
                "mode": "qr_sandbox" if client.sandbox_mode else "qr_bsc_usdc",
                "payee": client.payee_address,
                "tokenContract": BSC_USDC_CONTRACT,
                "chainId": 56,
            },
        )

    qr_svg_data_url = generate_qr_svg_data_url(client.payee_address)
    return {
        "data": {
            "order_id": order["id"],
            "draft_id": order["draft_id"],
            "payee_address": client.payee_address,
            "network": (
                "BNB Smart Chain (Sandbox)"
                if bool(order["is_sandbox"])
                else "BNB Smart Chain (BEP20)"
            ),
            "chain_id": 56,
            "token_contract": BSC_USDC_CONTRACT,
            "estimated_tokens": int(order["estimated_tokens"]),
            "item_count": int(order["item_count"]),
            "unit_price_per_1k": float(order["unit_price_per_1k"]),
            "amount_usdc": float(order["amount_usdc"]),
            "currency": str(order["currency"]),
            "sandbox_mode": bool(order["is_sandbox"]),
            "qr_svg_data_url": qr_svg_data_url,
            "status": str(order["status"]),
            "tx_hash": str(order.get("tx_hash") or ""),
            "payer_wallet": str(order.get("payer_wallet") or ""),
            "agent_id_name": str(order.get("agent_id_name") or ""),
        }
    }


@router.post("/pay/check-qr")
async def check_qr_pack_payment(body: CheckQrPaymentRequest, request: Request):
    repo = request.app.state.gateway_repository
    order = repo.get_payment_order(body.order_id)
    if order is None:
        raise HTTPException(
            404,
            detail={"code": "ORDER_NOT_FOUND", "message": "未找到对应的扫码支付订单。"},
        )
    if order["status"] == "bound":
        raise HTTPException(
            409,
            detail={"code": "ORDER_ALREADY_USED", "message": "该笔支付已绑定授权凭证。"},
        )
    if order["status"] == "settled":
        return {
            "data": {
                "order_id": order["id"],
                "status": "settled",
                "tx_hash": str(order["tx_hash"]),
                "payer_wallet": str(order["payer_wallet"]),
                "agent_id_name": str(order["agent_id_name"]),
                "amount_usdc": float(order["amount_usdc"]),
                "currency": str(order["currency"]),
                "sandbox_mode": bool(order["is_sandbox"]),
            }
        }

    client = BinanceWeb3PaymentClient()
    try:
        if client.sandbox_mode and body.simulate_sandbox:
            sim_payer = "0x88F29a1C4d5e6F708192A3b4C5D6e7F8091a39B1"
            sim_tx = (
                "0x"
                + hashlib.sha256(f"qr-sandbox:{order['id']}".encode()).hexdigest()
            )
            agent_id_name = await client.resolve_agent_id_label(sim_payer)
            updated = repo.settle_qr_payment_order(
                order["id"],
                payer_wallet=sim_payer,
                agent_id_name=agent_id_name,
                tx_hash=sim_tx,
                is_sandbox=True,
            )
        elif body.tx_hash and body.tx_hash.strip():
            clean_tx = body.tx_hash.strip()
            if repo.is_tx_hash_claimed(clean_tx, exclude_order_id=order["id"]):
                raise HTTPException(
                    409,
                    detail={
                        "code": "TX_ALREADY_CLAIMED",
                        "message": "该笔链上交易哈希已被其他授权订单核销使用。",
                    },
                )
            if client.sandbox_mode:
                if not TX_HASH_RE.match(clean_tx):
                    raise PaymentGatewayError(
                        "INVALID_TX_HASH",
                        "请输入有效的 BNB Chain 交易哈希（0x 开头 66 位字符）。",
                        422,
                    )
                sim_payer = "0x88F29a1C4d5e6F708192A3b4C5D6e7F8091a39B1"
                agent_id_name = await client.resolve_agent_id_label(sim_payer)
                updated = repo.settle_qr_payment_order(
                    order["id"],
                    payer_wallet=sim_payer,
                    agent_id_name=agent_id_name,
                    tx_hash=clean_tx,
                    is_sandbox=True,
                )
            else:
                verified = await client.verify_tx_hash_to_payee(
                    tx_hash=clean_tx,
                    min_amount_usdc=float(order["amount_usdc"]),
                )
                agent_id_name = await client.resolve_agent_id_label(
                    verified["payer_wallet"]
                )
                updated = repo.settle_qr_payment_order(
                    order["id"],
                    payer_wallet=verified["payer_wallet"],
                    agent_id_name=agent_id_name,
                    tx_hash=verified["tx_hash"],
                    is_sandbox=False,
                )
        else:
            matched = await client.scan_incoming_usdc_transfer(
                expected_amount_usdc=float(order["amount_usdc"]),
                start_block=int(order.get("start_block") or 0),
                is_claimed=lambda tx: repo.is_tx_hash_claimed(
                    tx, exclude_order_id=order["id"]
                ),
            )
            if matched is None:
                return {
                    "data": {
                        "order_id": order["id"],
                        "status": "pending",
                        "tx_hash": "",
                        "payer_wallet": "",
                        "agent_id_name": "",
                        "amount_usdc": float(order["amount_usdc"]),
                        "currency": str(order["currency"]),
                        "sandbox_mode": bool(order["is_sandbox"]),
                    }
                }
            agent_id_name = await client.resolve_agent_id_label(
                matched["payer_wallet"]
            )
            updated = repo.settle_qr_payment_order(
                order["id"],
                payer_wallet=matched["payer_wallet"],
                agent_id_name=agent_id_name,
                tx_hash=matched["tx_hash"],
                is_sandbox=False,
            )
    except PaymentGatewayError as exc:
        raise HTTPException(
            exc.status_code, detail={"code": exc.code, "message": str(exc)}
        ) from exc
    except RepositoryDeniedError as exc:
        raise HTTPException(
            409, detail={"code": "ORDER_CONFLICT", "message": str(exc)}
        ) from exc

    return {
        "data": {
            "order_id": updated["id"],
            "status": "settled",
            "tx_hash": str(updated["tx_hash"]),
            "payer_wallet": str(updated["payer_wallet"]),
            "agent_id_name": str(updated["agent_id_name"]),
            "amount_usdc": float(updated["amount_usdc"]),
            "currency": str(updated["currency"]),
            "sandbox_mode": bool(updated["is_sandbox"]),
        }
    }


@router.get("/mcp-exports")
async def list_mcp_export_billing(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    project_id: str | None = Query(default=None),
    include_subprojects: bool = Query(default=True),
    start_date: str | None = Query(default=None),
    end_date: str | None = Query(default=None),
    grant_id: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=120),
):
    store = request.app.state.vault_store
    repo = request.app.state.gateway_repository

    start_at = _normalize_date_bound(start_date, is_end=False)
    end_at = _normalize_date_bound(end_date, is_end=True)

    projects = store.list_projects()
    project_path_by_id = {
        str(p["project_id"]): str(p.get("full_path") or p["name"]) for p in projects
    }

    expanded_project_ids: list[str] | None = None
    clean_project_id = project_id.strip() if project_id else ""
    if clean_project_id:
        if include_subprojects:
            expanded = store.expand_project_scope([clean_project_id])
            expanded_project_ids = expanded if expanded else [clean_project_id]
        else:
            expanded_project_ids = [clean_project_id]

    unit_price, currency = GatewayService.billing_pricing()
    pay_client = BinanceWeb3PaymentClient()
    items, summary, total = repo.list_billing_page(
        page=page,
        page_size=page_size,
        project_ids=expanded_project_ids,
        start_at=start_at,
        end_at=end_at,
        grant_id=grant_id.strip() if grant_id else None,
        query=q.strip() if q else None,
        default_currency=currency,
    )

    for item in items:
        raw_ids: list[str] = item.get("project_ids", [])
        stored_names: list[str] = item.get("project_names", [])
        resolved_names: list[str] = []
        for idx, pid in enumerate(raw_ids):
            fallback = stored_names[idx] if idx < len(stored_names) else pid
            resolved_names.append(project_path_by_id.get(pid, fallback))
        item["project_names"] = resolved_names

    total_pages = math.ceil(total / page_size) if total > 0 else 0
    return {
        "data": {
            "pricing": {
                "unit_price_per_1k": unit_price,
                "currency": currency,
                "sandbox_mode": pay_client.sandbox_mode,
            },
            "summary": summary,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": total_pages,
            },
            "items": items,
        }
    }


@router.get("/usage-orders")
async def list_usage_orders(
    request: Request,
    status: str | None = Query(default=None, max_length=32),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    store = request.app.state.vault_store
    repo = request.app.state.gateway_repository
    pay_client = BinanceWeb3PaymentClient()
    pcfg = pay_client.pricing_config()

    projects = store.list_projects()
    project_path_by_id = {
        str(p["project_id"]): str(p.get("full_path") or p["name"]) for p in projects
    }

    result = repo.list_usage_orders_and_identities(
        status_filter=status,
        page=page,
        page_size=page_size,
        default_currency=str(pcfg["currency"]),
    )
    for order in result["orders"]:
        raw_ns = str(order.get("namespace") or "")
        if raw_ns and raw_ns != "—":
            parts = [p.strip() for p in raw_ns.split(",") if p.strip()]
            order["namespace_display"] = ", ".join(
                project_path_by_id.get(pid, pid) for pid in parts
            )
        else:
            order["namespace_display"] = "—"

    total = int(result["total"])
    total_pages = math.ceil(total / page_size) if total > 0 else 0
    return {
        "data": {
            "pricing": {
                "pricing_mode": pcfg["pricing_mode"],
                "price_per_call": pcfg["price_per_call"],
                "unit_price_per_1k": pcfg["unit_price_per_1k"],
                "currency": pcfg["currency"],
                "max_tokens_per_call": pcfg["max_tokens_per_call"],
                "network": "BNB Smart Chain",
                "protocol": "x402 v2",
                "sandbox_mode": pay_client.sandbox_mode,
                "payee_address": pay_client.payee_address,
            },
            "stats": result["stats"],
            "identities": result["identities"],
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": total_pages,
            },
            "orders": result["orders"],
        }
    }


@router.post("/x402-sim/quote")
async def create_x402_sim_quote(body: SimX402QuoteRequest, request: Request):
    repo = request.app.state.gateway_repository
    service = request.app.state.gateway_service
    store = request.app.state.vault_store
    adapter = request.app.state.everos_adapter

    if repo.status().get("paused"):
        raise HTTPException(
            403,
            detail={
                "code": "GATEWAY_PAUSED",
                "message": "外部网关已暂停访问，未创建支付订单、未扣费。",
            },
        )
    if not (await adapter.health()).reachable:
        raise HTTPException(
            503,
            detail={
                "code": "BACKEND_UNAVAILABLE",
                "message": "记忆底座暂不可用，未创建支付订单、未扣费。",
            },
        )
    try:
        grant = repo.get_grant(body.grant_id)
    except RepositoryDeniedError as exc:
        raise HTTPException(
            404,
            detail={
                "code": "GRANT_NOT_FOUND",
                "message": "未找到所选授权，未创建支付订单、未扣费。",
            },
        ) from exc

    if grant["status"] != "active":
        raise HTTPException(
            403,
            detail={
                "code": "GRANT_INACTIVE",
                "message": f"所选授权当前状态为 {grant['status']}，未创建支付订单、未扣费。",
            },
        )

    target_op = body.operation.strip()
    if grant["mode"] == "approved_pack":
        target_op = "read_memory_pack"
    elif target_op not in {"build_context", "read_memory_pack"}:
        target_op = "build_context"

    if target_op not in (grant.get("operations") or []):
        raise HTTPException(
            403,
            detail={
                "code": "OPERATION_NOT_GRANTED",
                "message": f"该授权未开放 {target_op} 服务权限，未创建支付订单、未扣费。",
            },
        )

    chosen_ns = (
        body.project_id.strip()
        if body.project_id and body.project_id.strip() in (grant.get("project_ids") or [])
        else (grant["project_ids"][0] if grant.get("project_ids") else "personal")
    )
    projects = {
        str(p["project_id"]): str(p.get("full_path") or p["name"])
        for p in store.list_projects()
    }

    pay_client = BinanceWeb3PaymentClient()
    pcfg = pay_client.pricing_config()
    amount = float(pcfg["price_per_call"])
    currency = str(pcfg["currency"])
    reqs = pay_client.build_x402_mcp_requirements(
        order_id="pending",
        grant_id=grant["id"],
        resource_path=(
            f"/api/v1/external/packs/{grant.get('pack_id')}/deliver"
            if target_op == "read_memory_pack"
            else "/api/v1/external/context/build"
        ),
        estimated_tokens=min(4000, int(grant.get("token_budget") or 4000)),
        item_count=0,
        unit_price_per_1k=float(pcfg["unit_price_per_1k"]),
        amount_usdc=amount,
        currency=currency,
    )
    reqs["simQuery"] = (body.query or "").strip()
    order = repo.create_simulated_x402_order(
        grant_id=grant["id"],
        grant_subject=str(grant["subject"]),
        namespace=chosen_ns,
        operation=target_op,
        estimated_tokens=min(4000, int(grant.get("token_budget") or 4000)),
        item_count=0,
        amount=amount,
        currency=currency,
        requirements=reqs,
    )
    _ = service
    return {
        "data": {
            "order_id": order["id"],
            "grant_id": grant["id"],
            "subject": grant["subject"],
            "operation": target_op,
            "namespace": chosen_ns,
            "namespace_display": projects.get(chosen_ns, chosen_ns),
            "amount": amount,
            "currency": currency,
            "protocol": "x402 v2（模拟）",
            "network": "BNB Smart Chain",
            "payee_address": pay_client.payee_address,
            "status": "pending",
            "status_label": "待支付",
        }
    }


@router.post("/x402-sim/execute")
async def execute_x402_sim_order(body: SimX402ExecuteRequest, request: Request):
    import json as _json

    repo = request.app.state.gateway_repository
    service = request.app.state.gateway_service
    order = repo.get_payment_order(body.order_id)
    if order is None:
        raise HTTPException(
            404, detail={"code": "ORDER_NOT_FOUND", "message": "未找到对应的调用订单。"}
        )

    scenario = body.scenario
    if scenario == "cancel":
        updated = repo.update_order_terminal_state(
            order["id"], status="cancelled", failure_reason="用户取消支付"
        )
    elif scenario == "identity_failed":
        updated = repo.update_order_terminal_state(
            order["id"],
            status="failed",
            failure_reason="Agent ID 身份验证未通过（支付前拦截，未扣费）",
        )
    elif scenario == "payment_failed":
        updated = repo.update_order_terminal_state(
            order["id"],
            status="failed",
            failure_reason="钱包余额或单日 x402 额度不足（未扣费）",
        )
    else:
        # Payment + Agent ID verified in simulation
        subj_slug = (
            str(order.get("grant_subject") or "demo")
            .removeprefix("agent:")
            .strip()
            .lower()[:16]
            or "demo"
        )
        sim_agent_id = f"{subj_slug}.ai"
        addr_hash = hashlib.sha256(f"wallet:{subj_slug}".encode()).hexdigest()[:40]
        sim_wallet = "0x" + addr_hash
        sim_tx = (
            str(order.get("tx_hash") or "").strip()
            or "0x"
            + hashlib.sha256(
                f"sim-tx:{order['id']}:{datetime.now(timezone.utc).isoformat()}".encode()
            ).hexdigest()
        )
        if order["status"] == "pending":
            order = repo.settle_qr_payment_order(
                order["id"],
                payer_wallet=sim_wallet,
                agent_id_name=sim_agent_id,
                tx_hash=sim_tx,
                is_sandbox=True,
            )

        if scenario == "service_retry":
            updated = order
        elif scenario == "revoked_after_pay":
            if order.get("grant_id"):
                try:
                    repo.revoke(str(order["grant_id"]))
                except Exception:
                    pass
            updated = repo.mark_mcp_order_undelivered(
                order["id"], reason="支付后访问授权已撤销"
            )
        else:
            # scenario in ("ok", "retry_deliver") -> Re-verify grant & deliver memory context!
            grant_id = str(order.get("grant_id") or "")
            try:
                grant = repo.get_grant(grant_id)
            except RepositoryDeniedError:
                grant = None

            if not grant or grant["status"] != "active" or repo.status().get("paused"):
                updated = repo.mark_mcp_order_undelivered(
                    order["id"], reason="复核时授权已失效或网关已暂停"
                )
            else:
                op = str(order.get("operation") or "build_context")
                ns = str(order.get("namespace") or "").split(",")[0].strip() or (
                    grant["project_ids"][0] if grant.get("project_ids") else "personal"
                )
                try:
                    reqs = _json.loads(order.get("requirements_json") or "{}")
                except ValueError:
                    reqs = {}
                sim_q = (body.query or reqs.get("simQuery") or "").strip()

                # Load authorized memories directly for simulated delivery preview & record billing
                scope = (
                    service.expand_search_scope([ns], grant["project_ids"])
                    if grant["mode"] == "live_scope"
                    else grant["project_ids"]
                )
                sources = await service.load_sources(scope)
                eligible = [
                    s
                    for s in sources
                    if s.namespace in scope
                    and s.project_id == s.namespace
                    and service._eligible(s)
                    and s.external_use == "allow"
                ]
                if sim_q:
                    matched = [
                        s
                        for s in eligible
                        if sim_q.casefold() in (s.content or "").casefold()
                    ]
                    if matched:
                        eligible = matched
                selected = eligible[:20]
                preview_payload = {
                    "decision": "allow",
                    "service": op,
                    "order_id": order["id"],
                    "agent_id": order.get("agent_id_name", ""),
                    "payer_wallet": order.get("payer_wallet", ""),
                    "delivered_count": len(selected),
                    "results": [
                        {
                            "memory_id": s.memory_id,
                            "revision": s.revision,
                            "namespace": s.namespace,
                            "text": (s.content or "")[:280],
                        }
                        for s in selected
                    ],
                }
                rendered_str = _json.dumps(preview_payload, ensure_ascii=False, indent=2)
                est_tok = max(1, len(rendered_str) // 3)
                content_sha = hashlib.sha256(rendered_str.encode("utf-8")).hexdigest()
                now_iso = datetime.now(timezone.utc).isoformat()
                req_id = f"sim_{order['id'].lower().replace('-', '_')}"
                with repo.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        """UPDATE pack_payment_orders
                           SET status = 'delivered', delivered_count = ?, estimated_tokens = ?
                           WHERE id = ?""",
                        (len(selected), est_tok, order["id"]),
                    )
                    db.execute(
                        """INSERT OR REPLACE INTO gateway_audit
                           (id, grant_id, operation, transport, created_at, deadline, outcome, reason, metadata_json)
                           VALUES (?, ?, ?, 'mcp', ?, ?, 'admitted', 'x402_sim_delivered', ?)""",
                        (
                            req_id,
                            grant["id"],
                            op,
                            now_iso,
                            now_iso,
                            _json.dumps(
                                {
                                    "content_sha256": content_sha,
                                    "payment": {
                                        "order_id": order["id"],
                                        "payer_wallet": order.get("payer_wallet", ""),
                                        "agent_id": order.get("agent_id_name", ""),
                                        "amount_usdc": float(order.get("amount_usdc") or 0.0),
                                        "currency": order.get("currency", "USDT"),
                                        "tx_hash": order.get("tx_hash", ""),
                                        "sandbox_mode": True,
                                    },
                                },
                                ensure_ascii=False,
                            ),
                        ),
                    )
                    db.execute(
                        """INSERT OR REPLACE INTO mcp_export_billing
                           (id, grant_id, grant_subject, project_ids_json, project_names_json,
                            operation, transport, pack_id, pack_format, item_count,
                            estimated_tokens, byte_size, unit_price_per_1k, cost_amount,
                            currency, content_sha256, payment_status, payer_wallet,
                            agent_id_name, tx_hash, is_sandbox, delivered_at, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, 'mcp', '', 'vault-memory/1', ?, ?, ?, 0.0, ?, ?, ?, 'delivered', ?, ?, ?, 1, ?, ?)""",
                        (
                            req_id,
                            grant["id"],
                            str(grant["subject"]),
                            _json.dumps([ns], ensure_ascii=False),
                            _json.dumps(
                                service.resolve_project_names([ns]), ensure_ascii=False
                            ),
                            op,
                            len(selected),
                            est_tok,
                            len(rendered_str.encode("utf-8")),
                            float(order.get("amount_usdc") or 0.0),
                            str(order.get("currency") or "USDT"),
                            content_sha,
                            str(order.get("payer_wallet") or ""),
                            str(order.get("agent_id_name") or ""),
                            str(order.get("tx_hash") or ""),
                            now_iso,
                            now_iso,
                        ),
                    )
                updated = repo.get_payment_order(order["id"]) or {}
                norm_st, st_label = repo.canonical_order_status(str(updated.get("status", "delivered")))
                return {
                    "data": {
                        "order": {
                            "order_id": str(updated["id"]),
                            "grant_id": str(updated.get("grant_id") or ""),
                            "subject": str(updated.get("grant_subject") or grant["subject"]),
                            "namespace": ns,
                            "operation": op,
                            "delivered_count": len(selected),
                            "amount": float(updated.get("amount_usdc") or 0.0),
                            "net_amount": float(updated.get("amount_usdc") or 0.0),
                            "currency": str(updated.get("currency") or "USDT"),
                            "status": norm_st,
                            "status_label": st_label,
                            "agent_id_name": str(updated.get("agent_id_name") or ""),
                            "payer_wallet": str(updated.get("payer_wallet") or ""),
                            "tx_hash": str(updated.get("tx_hash") or ""),
                            "is_sandbox": True,
                            "failure_reason": "",
                            "created_at": str(updated.get("created_at") or now_iso),
                        },
                        "delivered_preview": preview_payload,
                    }
                }

    norm_st, st_label = repo.canonical_order_status(str(updated.get("status", "pending")))
    amt = float(updated.get("amount_usdc") or 0.0)
    has_net = norm_st in ("delivered", "settled") and bool(str(updated.get("tx_hash") or "").strip())
    return {
        "data": {
            "order": {
                "order_id": str(updated["id"]),
                "grant_id": str(updated.get("grant_id") or ""),
                "subject": str(updated.get("grant_subject") or "—"),
                "namespace": str(updated.get("namespace") or "—"),
                "operation": str(updated.get("operation") or "build_context"),
                "delivered_count": int(updated.get("delivered_count") or 0),
                "amount": amt,
                "net_amount": amt if has_net else 0.0,
                "currency": str(updated.get("currency") or "USDT"),
                "status": norm_st,
                "status_label": st_label,
                "agent_id_name": str(updated.get("agent_id_name") or ""),
                "payer_wallet": str(updated.get("payer_wallet") or ""),
                "tx_hash": str(updated.get("tx_hash") or ""),
                "is_sandbox": bool(updated.get("is_sandbox", 1)),
                "failure_reason": str(updated.get("failure_reason") or ""),
                "created_at": str(updated.get("created_at") or ""),
            },
            "delivered_preview": None,
        }
    }
