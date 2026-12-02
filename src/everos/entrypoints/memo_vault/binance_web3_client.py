"""Binance Web3 API client (Wallet + B402 Payments V2 + BSC Agent ID) with local Sandbox mode."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

BINANCE_WEB3_BASE_URL = "https://web3.binance.com"
BSC_RPC_DEFAULT_URL = "https://bsc-dataseed.binance.org"
BSC_FALLBACK_RPC_URLS = (
    "https://bsc-rpc.publicnode.com",
    "https://bsc-dataseed.binance.org",
    "https://1rpc.io/bnb",
)
BSC_AGENT_ID_CONTRACT = "0x60b9262456de011f7d15a54cdd8c48baaa8b022f"
# Official Binance-Peg BSC-USD (USDT) & USDC contracts on BNB Smart Chain (Chain ID 56, 18 decimals)
BSC_USDT_CONTRACT = "0x55d398326f99059fF775485246999027B3197955"
BSC_USDC_CONTRACT = "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d"
BSC_STABLECOIN_BY_CURRENCY = {"USDT": BSC_USDT_CONTRACT, "USDC": BSC_USDC_CONTRACT}
BSC_STABLECOIN_CONTRACTS = {address.lower() for address in BSC_STABLECOIN_BY_CURRENCY.values()}
ERC20_TRANSFER_TOPIC = (
    "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)
DEFAULT_SANDBOX_PAYEE = "0x000000000000000000000000000000000000dEaD"
EVM_ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
TX_HASH_RE = re.compile(r"^0x[a-fA-F0-9]{64}$")


def _load_repo_dotenv() -> None:
    """Load /root/EverOS/.env defaults without overriding explicit process env vars."""
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    env_path = Path(__file__).resolve().parents[4] / ".env"
    if not env_path.is_file():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


class PaymentGatewayError(RuntimeError):
    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def is_valid_evm_address(address: str) -> bool:
    return bool(EVM_ADDRESS_RE.match(address.strip()))


class BinanceWeb3PaymentClient:
    """Handles Binance Web3 Wallet balance checks, Agent ID checks, and B402 settlement.

    When ``sandbox_mode`` is True (default until ``MEMO_VAULT_PAYMENT_SANDBOX=0`` and API
    credentials are provided), all wallet balance lookups and B402 payment settlements
    run deterministically offline with zero real token deduction.
    """

    def __init__(self) -> None:
        _load_repo_dotenv()
        self.api_key = os.environ.get("MEMO_VAULT_BINANCE_API_KEY", "").strip()
        self.secret_key = os.environ.get("MEMO_VAULT_BINANCE_SECRET_KEY", "").strip()
        self.enable_b402 = os.environ.get("MEMO_VAULT_ENABLE_B402", "0").strip() == "1"
        self.base_url = os.environ.get(
            "MEMO_VAULT_BINANCE_WEB3_URL", BINANCE_WEB3_BASE_URL
        ).rstrip("/")
        self.bsc_rpc_url = os.environ.get(
            "MEMO_VAULT_BSC_RPC_URL", BSC_RPC_DEFAULT_URL
        ).strip()
        self.payee_address = (
            os.environ.get("MEMO_VAULT_PAYEE_ADDRESS", "").strip()
            or DEFAULT_SANDBOX_PAYEE
        )
        raw_sandbox = os.environ.get("MEMO_VAULT_PAYMENT_SANDBOX")
        if raw_sandbox is None:
            self.sandbox_mode = not is_valid_evm_address(
                os.environ.get("MEMO_VAULT_PAYEE_ADDRESS", "")
            )
        else:
            self.sandbox_mode = raw_sandbox.strip() != "0"

    @staticmethod
    def require_pack_payment() -> bool:
        # Disabled by default in pre-grant web flow; set MEMO_VAULT_REQUIRE_PACK_PAYMENT=1 to re-enable.
        return os.environ.get("MEMO_VAULT_REQUIRE_PACK_PAYMENT", "0").strip() == "1"

    @staticmethod
    def require_mcp_delivery_payment() -> bool:
        # Controls x402 payment gate when external Agent calls MCP memory export.
        _load_repo_dotenv()
        return (
            os.environ.get("MEMO_VAULT_REQUIRE_MCP_DELIVERY_PAYMENT", "0").strip()
            == "1"
        )

    @staticmethod
    def require_agent_id() -> bool:
        _load_repo_dotenv()
        return os.environ.get("MEMO_VAULT_REQUIRE_AGENT_ID", "1").strip() == "1"

    @staticmethod
    def paid_mcp_operations() -> set[str]:
        _load_repo_dotenv()
        raw = os.environ.get(
            "MEMO_VAULT_PAID_MCP_OPERATIONS", "build_context,read_memory_pack"
        )
        return {item.strip() for item in raw.split(",") if item.strip()}

    @staticmethod
    def pricing_config() -> dict[str, Any]:
        _load_repo_dotenv()
        raw_mode = os.environ.get("MEMO_VAULT_PRICING_MODE", "").strip().lower()
        if raw_mode in {"per_call", "per_token"}:
            mode = raw_mode
        elif "MEMO_VAULT_MCP_PRICE_PER_1K_TOKENS" in os.environ and (
            "MEMO_VAULT_MCP_PRICE_PER_CALL" not in os.environ
        ):
            mode = "per_token"
        else:
            mode = "per_call"

        try:
            price_per_call = float(
                os.environ.get("MEMO_VAULT_MCP_PRICE_PER_CALL", "0.001")
            )
            if price_per_call < 0:
                price_per_call = 0.001
        except ValueError:
            price_per_call = 0.001

        try:
            unit_price_per_1k = float(
                os.environ.get("MEMO_VAULT_MCP_PRICE_PER_1K_TOKENS", "0.002")
            )
            if unit_price_per_1k < 0:
                unit_price_per_1k = 0.002
        except ValueError:
            unit_price_per_1k = 0.002

        default_curr = "USDT" if mode == "per_call" else "USDC"
        currency = (
            os.environ.get("MEMO_VAULT_BILLING_CURRENCY", default_curr).strip()
            or default_curr
        )
        token_contract = (
            BSC_USDT_CONTRACT if currency.upper() == "USDT" else BSC_USDC_CONTRACT
        )
        return {
            "pricing_mode": mode,
            "price_per_call": round(price_per_call, 6),
            "unit_price_per_1k": round(unit_price_per_1k, 6),
            "currency": currency,
            "token_contract": token_contract,
            "max_tokens_per_call": 4000,
        }

    @staticmethod
    def calculate_pack_fee(
        estimated_tokens: int, unit_price_per_1k: float
    ) -> float:
        cfg = BinanceWeb3PaymentClient.pricing_config()
        if cfg["pricing_mode"] == "per_call":
            return cfg["price_per_call"]
        if unit_price_per_1k <= 0 or estimated_tokens <= 0:
            return 0.0
        try:
            min_fee = float(os.environ.get("MEMO_VAULT_MCP_MIN_FEE_USDC", "0.001"))
        except ValueError:
            min_fee = 0.001
        raw_cost = round((estimated_tokens / 1000.0) * unit_price_per_1k, 6)
        return round(max(min_fee, raw_cost), 6)

    @staticmethod
    def allocate_unique_qr_amount(
        base_amount: float, taken_amounts: set[float]
    ) -> float:
        base = round(base_amount, 6)
        if base <= 0:
            return 0.0
        if base not in taken_amounts:
            return base
        for step in range(1, 1000):
            candidate = round(base + step * 0.000001, 6)
            if candidate not in taken_amounts:
                return candidate
        return round(base + 0.001, 6)

    def _rpc_urls(self) -> list[str]:
        urls: list[str] = []
        for url in (self.bsc_rpc_url, *BSC_FALLBACK_RPC_URLS):
            clean = url.strip()
            if clean and clean not in urls:
                urls.append(clean)
        return urls

    async def resolve_agent_id_label(self, address: str) -> str:
        if not is_valid_evm_address(address):
            return ""
        if self.sandbox_mode:
            return f"agent-{address.strip()[2:6].lower()}.ai"
        has_id = await self._check_bsc_agent_id(address.strip())
        return "Verified .ai Holder" if has_id else ""

    async def get_latest_bsc_block(self) -> int:
        if self.sandbox_mode:
            return 0
        async with httpx.AsyncClient(timeout=5.0) as client:
            for rpc_url in self._rpc_urls():
                try:
                    resp = await client.post(
                        rpc_url,
                        json={
                            "jsonrpc": "2.0",
                            "id": 10,
                            "method": "eth_blockNumber",
                            "params": [],
                        },
                    )
                    res = resp.json().get("result")
                    if isinstance(res, str) and res.startswith("0x"):
                        return int(res, 16)
                except Exception:
                    continue
        return 0

    async def scan_incoming_usdc_transfer(
        self,
        *,
        expected_amount_usdc: float,
        start_block: int,
        is_claimed: Callable[[str], bool],
    ) -> dict[str, Any] | None:
        """Scan recent BNB Chain USDC Transfer logs to payee matching exact 6-decimal amount."""
        if self.sandbox_mode:
            return None
        if not is_valid_evm_address(self.payee_address) or (
            self.payee_address == DEFAULT_SANDBOX_PAYEE
        ):
            return None

        latest = await self.get_latest_bsc_block()
        if latest > 0:
            lower_bound = start_block - 5 if start_block > 0 else latest - 200
            from_block = hex(max(0, lower_bound, latest - 600))
        else:
            from_block = "latest"

        payee_topic = "0x" + self.payee_address.lower().removeprefix("0x").rjust(64, "0")
        logs: list[dict[str, Any]] | None = None
        async with httpx.AsyncClient(timeout=6.0) as client:
            for rpc_url in self._rpc_urls():
                try:
                    resp = await client.post(
                        rpc_url,
                        json={
                            "jsonrpc": "2.0",
                            "id": 11,
                            "method": "eth_getLogs",
                            "params": [
                                {
                                    "address": BSC_USDC_CONTRACT,
                                    "fromBlock": from_block,
                                    "toBlock": "latest",
                                    "topics": [ERC20_TRANSFER_TOPIC, None, payee_topic],
                                }
                            ],
                        },
                    )
                    payload = resp.json()
                    if isinstance(payload.get("result"), list):
                        logs = payload["result"]
                        break
                except Exception:
                    continue

        if not logs:
            return None

        for log in reversed(logs):
            if str(log.get("address", "")).lower() != BSC_USDC_CONTRACT.lower():
                continue
            tx_hash = str(log.get("transactionHash") or "").strip()
            if not TX_HASH_RE.match(tx_hash) or is_claimed(tx_hash):
                continue
            topics = [str(t).lower() for t in (log.get("topics") or [])]
            if (
                len(topics) < 3
                or topics[0] != ERC20_TRANSFER_TOPIC
                or topics[2] != payee_topic
            ):
                continue
            transferred_wei = int(log.get("data", "0x0"), 16)
            transferred_usdc = round(transferred_wei / 1e18, 6)
            if abs(transferred_usdc - expected_amount_usdc) <= 5e-7:
                payer_addr = "0x" + topics[1][-40:]
                return {
                    "tx_hash": tx_hash,
                    "payer_wallet": payer_addr,
                    "amount_usdc": transferred_usdc,
                }
        return None

    async def verify_tx_hash_to_payee(
        self,
        *,
        tx_hash: str,
        min_amount_usdc: float,
        currency: str | None = None,
    ) -> dict[str, Any]:
        """Verify a BSC stablecoin transfer, restricted to the order asset when supplied."""
        import asyncio

        clean_tx = tx_hash.strip()
        if not TX_HASH_RE.match(clean_tx):
            raise PaymentGatewayError(
                "INVALID_TX_HASH", "请输入有效的 BNB Chain 交易哈希（0x 开头 66 位字符）。", 422
            )
        if not is_valid_evm_address(self.payee_address) or (
            self.payee_address == DEFAULT_SANDBOX_PAYEE
        ):
            raise PaymentGatewayError(
                "PAYEE_ADDRESS_MISSING",
                "尚未配置平台正式收款钱包地址（MEMO_VAULT_PAYEE_ADDRESS）。",
                503,
            )

        allowed_contracts = BSC_STABLECOIN_CONTRACTS
        asset_label = "USDT 或 USDC"
        if currency is not None:
            asset_label = currency.strip().upper()
            token_contract = BSC_STABLECOIN_BY_CURRENCY.get(asset_label)
            if token_contract is None:
                raise PaymentGatewayError("UNSUPPORTED_CURRENCY", "订单币种不受支持。", 422)
            allowed_contracts = {token_contract.lower()}

        min_wei = int(round(min_amount_usdc * 1_000_000)) * (10**12)
        payee_topic = "0x" + self.payee_address.lower().removeprefix("0x").rjust(64, "0")

        receipt: dict[str, Any] | None = None
        async with httpx.AsyncClient(timeout=6.0) as client:
            for attempt in range(4):
                for rpc_url in self._rpc_urls():
                    try:
                        resp = await client.post(
                            rpc_url,
                            json={
                                "jsonrpc": "2.0",
                                "id": 12,
                                "method": "eth_getTransactionReceipt",
                                "params": [clean_tx],
                            },
                        )
                        res = resp.json().get("result")
                        if isinstance(res, dict):
                            receipt = res
                            break
                    except Exception:
                        continue
                if receipt is not None:
                    break
                if attempt < 3:
                    await asyncio.sleep(1.2)

        if not receipt:
            raise PaymentGatewayError(
                "TX_NOT_CONFIRMED",
                "链上交易尚未打包确认或未在 BNB Smart Chain 查到该哈希，请稍后重试。",
                402,
            )
        if receipt.get("status") != "0x1":
            raise PaymentGatewayError("TX_REVERTED", "该笔链上交易执行失败。", 402)

        for log in receipt.get("logs") or []:
            if (
                str(log.get("address", "")).lower()
                not in allowed_contracts
            ):
                continue
            topics = [str(t).lower() for t in (log.get("topics") or [])]
            if (
                len(topics) >= 3
                and topics[0] == ERC20_TRANSFER_TOPIC
                and topics[2] == payee_topic
            ):
                transferred_wei = int(log.get("data", "0x0"), 16)
                if transferred_wei >= min_wei:
                    payer_addr = "0x" + topics[1][-40:]
                    return {
                        "tx_hash": clean_tx,
                        "payer_wallet": payer_addr,
                        "amount_usdc": round(transferred_wei / 1e18, 6),
                    }

        raise PaymentGatewayError(
            "TRANSFER_LOG_MISMATCH",
            f"该交易中未检测到转入收款地址 {self.payee_address[:8]}… 的足额 BNB Chain {asset_label} 记录。",
            402,
        )

    def _signed_headers(
        self, method: str, path_with_build: str, body_str: str = ""
    ) -> dict[str, str]:
        timestamp = (
            datetime.now(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        payload = f"{timestamp}{method.upper()}{path_with_build}{body_str}"
        digest = hmac.new(
            self.secret_key.encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha256,
        ).digest()
        signature = base64.b64encode(digest).decode("ascii")
        return {
            "Content-Type": "application/json",
            "X-OC-APIKEY": self.api_key,
            "X-OC-TIMESTAMP": timestamp,
            "X-OC-SIGN": signature,
            "X-OC-RECV-WINDOW": "10000",
        }

    async def get_wallet_status(self, address: str) -> dict[str, Any]:
        clean = address.strip()
        if not is_valid_evm_address(clean):
            raise PaymentGatewayError(
                "INVALID_WALLET_ADDRESS", "请输入有效的 0x 钱包地址。", 422
            )

        if self.sandbox_mode:
            short = clean[2:6].lower()
            return {
                "address": clean,
                "chain_id": 56,
                "network": "BNB Smart Chain (Sandbox)",
                "sandbox_mode": True,
                "usdc_balance": 100.0,
                "has_agent_id": True,
                "agent_id_name": f"agent-{short}.ai",
            }

        has_agent_id = await self._check_bsc_agent_id(clean)
        usdc_balance = await self._fetch_live_usdc_balance(clean)
        return {
            "address": clean,
            "chain_id": 56,
            "network": "BNB Smart Chain",
            "sandbox_mode": False,
            "usdc_balance": usdc_balance,
            "has_agent_id": has_agent_id,
            "agent_id_name": "Verified .ai Holder" if has_agent_id else "",
        }

    async def _check_bsc_agent_id(self, address: str) -> bool:
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                return await self._has_agent_id_on_chain(client, address, strict=False)
        except Exception:
            return False

    async def _has_agent_id_on_chain(
        self, client: httpx.AsyncClient, address: str, *, strict: bool = True, rpc_url: str | None = None
    ) -> bool:
        call_data = "0x70a08231" + address.lower().removeprefix("0x").rjust(64, "0")
        response = await client.post(
            rpc_url or self.bsc_rpc_url,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_call",
                "params": [{"to": BSC_AGENT_ID_CONTRACT, "data": call_data}, "latest"],
            },
        )
        response.raise_for_status()
        payload = response.json()
        result = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(result, str) or (strict and not re.fullmatch(r"0x[0-9a-fA-F]{64}", result)):
            raise ValueError("Invalid Agent ID balance response.")
        return int(result, 16) > 0

    async def lookup_agent_id(self, name: str) -> bool:
        """Check a public name without relying on sandbox identities or merchant credentials."""
        proxy = os.environ.get("MEMO_VAULT_LOOKUP_PROXY", "").strip() or None
        async with httpx.AsyncClient(timeout=5.0, proxy=proxy) as client:
            response = await client.get(
                "https://nameapi.space.id/getAddress", params={"domain": name}
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("Invalid SPACE ID response.")
            if payload.get("code") == 1 and payload.get("msg") == "no corresponding address found":
                return False
            address = payload.get("address")
            if not isinstance(address, str) or not is_valid_evm_address(address):
                raise ValueError("Invalid SPACE ID address.")
            if int(address, 16) == 0:
                return False
            for rpc_url in self._rpc_urls():
                try:
                    return await self._has_agent_id_on_chain(client, address, rpc_url=rpc_url)
                except (httpx.HTTPError, ValueError):
                    continue
            raise ValueError("All Agent ID RPC endpoints are unavailable.")

    async def _fetch_live_usdc_balance(self, address: str) -> float:
        # Query Binance Web3 Wallet API if key configured; fallback to BSC ERC-20 balanceOf RPC.
        if self.api_key and self.secret_key:
            path = "/build/api/v1/wallet/token/balance"
            body_str = json.dumps(
                {
                    "address": address,
                    "binanceChainId": "56",
                    "contractAddresses": [BSC_USDC_CONTRACT],
                },
                separators=(",", ":"),
            )
            try:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    resp = await client.post(
                        self.base_url + path,
                        content=body_str,
                        headers=self._signed_headers("POST", path, body_str),
                    )
                    if resp.is_success:
                        data = resp.json().get("data") or []
                        if isinstance(data, list) and data:
                            return round(float(data[0].get("balance", 0.0)), 6)
            except Exception:
                pass

        padded_addr = address.lower().removeprefix("0x").rjust(64, "0")
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                resp = await client.post(
                    self.bsc_rpc_url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "eth_call",
                        "params": [
                            {"to": BSC_USDC_CONTRACT, "data": "0x70a08231" + padded_addr},
                            "latest",
                        ],
                    },
                )
                raw = int(resp.json().get("result", "0x0"), 16)
                return round(raw / 1e18, 6)
        except Exception:
            return 0.0

    def build_payment_requirements(
        self,
        *,
        order_id: str,
        draft_id: str,
        amount_usdc: float,
        currency: str,
        payer_address: str,
        estimated_tokens: int,
    ) -> dict[str, Any]:
        # Binance-Peg USDC on BNB Smart Chain uses 18 decimals for ERC-20 transfer
        wei_amount = int(round(amount_usdc * 1_000_000)) * (10**12)
        padded_payee = self.payee_address.lower().removeprefix("0x").rjust(64, "0")
        padded_amount = hex(wei_amount)[2:].rjust(64, "0")
        # ERC-20 transfer(address,uint256) selector = 0xa9059cbb
        erc20_transfer_data = f"0xa9059cbb{padded_payee}{padded_amount}"

        atomic_units = str(int(round(amount_usdc * 1_000_000)))
        nonce = "0x" + secrets.token_hex(16)
        payment_mode = (
            "sandbox"
            if self.sandbox_mode
            else ("b402" if self.enable_b402 else "bsc_erc20_transfer")
        )
        sign_message = (
            f"MEMO Vault MCP Memory Pack Payment\n"
            f"Order: {order_id}\n"
            f"Draft: {draft_id}\n"
            f"Tokens: {estimated_tokens}\n"
            f"Amount: {amount_usdc:.6f} {currency}\n"
            f"Payee: {self.payee_address}\n"
            f"Network: eip155:56\n"
            f"Nonce: {nonce}"
        )
        return {
            "x402Version": 2,
            "mode": payment_mode,
            "sandbox": self.sandbox_mode,
            "orderId": order_id,
            "signMessage": sign_message,
            "nonce": nonce,
            "erc20TransferTx": {
                "chainId": "0x38",
                "to": BSC_USDC_CONTRACT,
                "value": "0x0",
                "data": erc20_transfer_data,
                "weiAmount": str(wei_amount),
                "payee": self.payee_address,
            },
            "accepts": [
                {
                    "scheme": "exact",
                    "network": "eip155:56",
                    "asset": BSC_USDC_CONTRACT,
                    "amount": atomic_units,
                    "displayAmount": f"{amount_usdc:.6f}",
                    "currency": currency,
                    "payTo": self.payee_address,
                    "extra": {
                        "name": "USD Coin",
                        "version": "2",
                        "assetTransferMethod": "eip3009",
                    },
                }
            ],
            "payer": payer_address,
        }

    def build_x402_mcp_requirements(
        self,
        *,
        order_id: str,
        grant_id: str,
        resource_path: str,
        estimated_tokens: int,
        item_count: int,
        unit_price_per_1k: float,
        amount_usdc: float,
        currency: str,
    ) -> dict[str, Any]:
        """Build standard x402 v2 paymentRequirements for Binance Agentic Wallet (baw)."""
        wei_amount = int(round(amount_usdc * 1_000_000)) * (10**12)
        atomic_units = str(int(round(amount_usdc * 1_000_000)))
        payment_mode = (
            "sandbox"
            if self.sandbox_mode
            else ("b402" if self.enable_b402 else "bsc_erc20_or_x402")
        )
        cfg = self.pricing_config()
        asset_contract = (
            BSC_USDT_CONTRACT if currency.upper() == "USDT" else BSC_USDC_CONTRACT
        )
        token_name = "Tether USD" if currency.upper() == "USDT" else "USD Coin"
        desc = (
            f"MEMO Vault Memory Context ({amount_usdc:.6f} {currency} / call, up to 4,000 tokens)"
            if cfg["pricing_mode"] == "per_call"
            else f"MEMO Vault Memory Context ({item_count} items, {estimated_tokens} tokens @ {unit_price_per_1k} {currency}/1K)"
        )
        return {
            "x402Version": 2,
            "orderId": order_id,
            "grantId": grant_id,
            "pricingMode": cfg["pricing_mode"],
            "mode": payment_mode,
            "sandbox": self.sandbox_mode,
            "requireAgentId": self.require_agent_id(),
            "agentIdContract": BSC_AGENT_ID_CONTRACT,
            "resource": {
                "url": resource_path,
                "description": desc,
                "mimeType": "application/json",
            },
            "accepts": [
                {
                    "scheme": "exact",
                    "network": "eip155:56",
                    "maxAmountRequired": atomic_units,
                    "amount": atomic_units,
                    "displayAmount": f"{amount_usdc:.6f}",
                    "currency": currency,
                    "asset": asset_contract,
                    "payTo": self.payee_address,
                    "maxTimeoutSeconds": 300,
                    "extra": {
                        "name": token_name,
                        "version": "2",
                        "assetTransferMethod": "eip3009",
                        "binanceChainId": "56",
                        "tokenDecimals": 18,
                        "weiAmount": str(wei_amount),
                    },
                }
            ],
            "agentInstructions": {
                "consentPolicy": (
                    "Before paying, check whether the user has authorized spending for this task. "
                    f"If not yet authorized, ask the user for consent to pay {amount_usdc:.6f} {currency} "
                    f"({estimated_tokens} tokens). Stop if the user declines."
                ),
                "walletPrecheck": (
                    "Run Binance Agentic Wallet precheck (balance & daily quota) via "
                    "`baw x402-payment preview` or `baw wallet balance --json`."
                ),
                "submitPayment": (
                    "Sign x402 payment via `baw x402-payment sign` and pass `payment_signature` "
                    "with `order_id` when calling the MCP tool again."
                    if payment_mode == "b402"
                    else f"Transfer the exact quoted amount in {currency} on BNB Smart Chain 56 "
                    "to `payTo` and pass `tx_hash` with `order_id` when calling the MCP tool again."
                    if payment_mode == "bsc_erc20_or_x402"
                    else "Use a sandbox payment credential with `order_id`."
                ),
            },
        }

    @staticmethod
    def _parse_x402_signature_payload(
        raw_signature: str,
        requirements: dict[str, Any],
        payer_hint: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Parse base64 JSON, raw JSON, or hex signature into B402 paymentPayload + payer address."""
        clean = raw_signature.strip()
        parsed_obj: dict[str, Any] | None = None
        if clean.startswith("{"):
            try:
                parsed_obj = json.loads(clean)
            except ValueError:
                parsed_obj = None
        elif not clean.startswith("0x"):
            try:
                padded = clean + "=" * ((4 - len(clean) % 4) % 4)
                decoded = base64.b64decode(padded).decode("utf-8")
                if decoded.strip().startswith("{"):
                    parsed_obj = json.loads(decoded)
            except Exception:
                parsed_obj = None

        extracted_payer = (payer_hint or "").strip()
        if isinstance(parsed_obj, dict):
            inner_payload = parsed_obj.get("payload")
            if isinstance(inner_payload, dict):
                auth = inner_payload.get("authorization")
                if isinstance(auth, dict) and isinstance(auth.get("from"), str):
                    extracted_payer = auth["from"].strip()
                elif isinstance(inner_payload.get("payer"), str):
                    extracted_payer = inner_payload["payer"].strip()
            if isinstance(parsed_obj.get("payer"), str) and not extracted_payer:
                extracted_payer = parsed_obj["payer"].strip()
            if "x402Version" in parsed_obj and "payload" in parsed_obj:
                if "accepted" not in parsed_obj and requirements.get("accepts"):
                    parsed_obj = {
                        **parsed_obj,
                        "accepted": requirements["accepts"][0],
                    }
                return parsed_obj, extracted_payer

        return (
            {
                "x402Version": 2,
                "accepted": (requirements.get("accepts") or [{}])[0],
                "payload": {"signature": clean},
            },
            extracted_payer,
        )

    async def verify_and_settle_mcp_payment(
        self,
        *,
        order: dict[str, Any],
        payment_signature: str | None = None,
        tx_hash: str | None = None,
        payer_address: str | None = None,
    ) -> dict[str, Any]:
        """Verify x402 payment + BNB Chain Agent ID (.ai) BEFORE settling funds.

        Follows the strict anti-loss sequence:
        1. Verify signature / receipt & extract payer wallet address;
        2. Verify payer holds BNB Chain Agent ID (.ai) when required (abort BEFORE settle if missing);
        3. Settle funds and return payer_wallet, agent_id_name, and tx_hash.
        """
        clean_sig = (payment_signature or "").strip()
        clean_tx = (tx_hash or "").strip()
        clean_payer = (payer_address or "").strip()

        if not clean_sig and not clean_tx:
            raise PaymentGatewayError(
                "PAYMENT_REQUIRED", "未提供有效的 x402 支付签名或交易哈希。", 402
            )

        requirements = json.loads(order.get("requirements_json") or "{}")

        from . import contract_payment
        if contract_payment.enabled() or requirements.get("mode") == "memo_contract":
            quotation = requirements.get("memoContract")
            if not quotation or not clean_tx:
                raise PaymentGatewayError("PAYMENT_REQUIRED", "需要 MEMO 合约付款交易回执。", 402)
            try:
                await contract_payment.verify(quotation, clean_tx)
            except (ValueError, KeyError, TimeoutError) as exc:
                raise PaymentGatewayError("CONTRACT_RECEIPT_INVALID", str(exc), 402) from exc
            return {"settled": True, "sandbox_mode": False,
                    "payer_wallet": quotation["payer"], "agent_id_name": "Verified .ai Holder",
                    "tx_hash": clean_tx.lower(), "network": f"eip155:{quotation['chainId']}"}

        # 1) Local Sandbox Mode (deterministic offline verification for dev & unit tests)
        if self.sandbox_mode:
            parsed_payload, extracted_payer = (
                self._parse_x402_signature_payload(clean_sig, requirements, clean_payer)
                if clean_sig
                else ({}, clean_payer)
            )
            _ = parsed_payload
            resolved_payer = (
                extracted_payer
                if is_valid_evm_address(extracted_payer)
                else "0x71C95911E9a5D330f4D621842EC243EE134389A2"
            )
            if clean_sig and len(clean_sig) < 8:
                raise PaymentGatewayError(
                    "INVALID_PAYMENT_SIGNATURE",
                    "沙盒 x402 支付签名格式无效，拒绝交付。",
                    402,
                )
            if clean_tx and not TX_HASH_RE.match(clean_tx):
                raise PaymentGatewayError(
                    "INVALID_TX_HASH",
                    "交易哈希格式无效（需为 0x 开头 66 位十六进制字符）。",
                    422,
                )
            # Allow simulating missing Agent ID in tests via address suffix 0000 or env var
            sandbox_has_id = (
                os.environ.get("MEMO_VAULT_SANDBOX_HAS_AGENT_ID", "1").strip() != "0"
                and not resolved_payer.lower().endswith("0000")
            )
            if self.require_agent_id() and not sandbox_has_id:
                raise PaymentGatewayError(
                    "AGENT_ID_REQUIRED",
                    f"付款钱包 {resolved_payer} 未持有有效的 BNB Chain Agent ID (.ai)，已拒绝结算（未扣款）。",
                    403,
                )
            settled_tx = clean_tx or (
                "0x"
                + hashlib.sha256(
                    f"mcp-sandbox:{order['id']}:{resolved_payer}:{clean_sig}".encode()
                ).hexdigest()
            )
            return {
                "settled": True,
                "sandbox_mode": True,
                "payer_wallet": resolved_payer,
                "agent_id_name": (
                    f"agent-{resolved_payer[2:6].lower()}.ai" if sandbox_has_id else ""
                ),
                "tx_hash": settled_tx,
                "network": "eip155:56",
            }

        if not is_valid_evm_address(self.payee_address) or (
            self.payee_address == DEFAULT_SANDBOX_PAYEE
        ):
            raise PaymentGatewayError(
                "PAYEE_ADDRESS_MISSING",
                "Vault 尚未配置平台收款地址（MEMO_VAULT_PAYEE_ADDRESS）。",
                503,
            )

        # If caller passed a 0x...64 tx_hash inside payment_signature when B402 is off, treat as tx_hash
        if not clean_tx and TX_HASH_RE.match(clean_sig) and not self.enable_b402:
            clean_tx = clean_sig
            clean_sig = ""

        # 2) Verify a direct BSC transfer against the order asset.
        if clean_tx:
            verified = await self.verify_tx_hash_to_payee(
                tx_hash=clean_tx,
                min_amount_usdc=float(order["amount_usdc"]),
                currency=str(order["currency"]),
            )
            resolved_payer = verified["payer_wallet"]
            has_agent_id = await self._check_bsc_agent_id(resolved_payer)
            if self.require_agent_id() and not has_agent_id:
                raise PaymentGatewayError(
                    "AGENT_ID_REQUIRED",
                    f"付款钱包 {resolved_payer} 未通过 BNB Chain Agent ID (.ai) 验证，拒绝交付，请核对结算状态。",
                    403,
                )
            return {
                "settled": True,
                "sandbox_mode": False,
                "payer_wallet": resolved_payer,
                "agent_id_name": "Verified .ai Holder" if has_agent_id else "",
                "tx_hash": verified["tx_hash"],
                "network": "eip155:56",
            }

        # 3) Official Binance Web3 B402 / x402 Off-Chain Signature Verification & Gasless Settlement
        if not self.enable_b402:
            raise PaymentGatewayError(
                "B402_NOT_ENABLED",
                (
                    "当前 Vault 网关尚未开启 B402 免 Gas 商户通道（MEMO_VAULT_ENABLE_B402=0）。"
                    "请使用 Agentic Wallet 执行链上转账 `baw wallet send` 并传入 `tx_hash`，"
                    "或在开启 B402 商户权限后重试。"
                ),
                402,
            )
        if not (self.api_key and self.secret_key):
            raise PaymentGatewayError(
                "BINANCE_API_KEY_MISSING",
                "Vault 尚未配置 Binance Web3 API 密钥。",
                503,
            )

        payment_payload, extracted_payer = self._parse_x402_signature_payload(
            clean_sig, requirements, clean_payer
        )
        b402_body = {
            "x402Version": 2,
            "paymentPayload": payment_payload,
            "paymentRequirements": requirements,
        }
        verify_path = "/build/papi/v2/b402/verify"
        settle_path = "/build/papi/v2/b402/settle"
        body_str = json.dumps(b402_body, separators=(",", ":"))

        async with httpx.AsyncClient(timeout=20.0) as client:
            # Step 3a: Verify signature first (NO on-chain deduction yet)
            v_resp = await client.post(
                self.base_url + verify_path,
                content=body_str,
                headers=self._signed_headers("POST", verify_path, body_str),
            )
            v_data = v_resp.json() if v_resp.content else {}
            if not v_resp.is_success or v_data.get("isValid") is False:
                reason = (
                    v_data.get("invalidReason")
                    or v_data.get("errorReason")
                    or f"HTTP {v_resp.status_code}"
                )
                raise PaymentGatewayError(
                    "B402_VERIFY_FAILED",
                    f"x402 支付签名验证未通过（未扣款）：{reason}",
                    402,
                )

            resolved_payer = str(
                v_data.get("payer") or extracted_payer or ""
            ).strip()
            if not is_valid_evm_address(resolved_payer):
                raise PaymentGatewayError(
                    "PAYER_ADDRESS_UNKNOWN",
                    "无法从 x402 签名载荷识别有效的付款钱包地址（未扣款）。",
                    402,
                )

            # Step 3b: Verify BNB Chain Agent ID (.ai) BEFORE calling /settle!
            has_agent_id = await self._check_bsc_agent_id(resolved_payer)
            if self.require_agent_id() and not has_agent_id:
                raise PaymentGatewayError(
                    "AGENT_ID_REQUIRED",
                    f"付款钱包 {resolved_payer} 未持有 BNB Chain Agent ID (.ai)，已中止结算（未扣款）。",
                    403,
                )

            # Step 3c: Settle on-chain via Binance B402 Facilitator
            s_resp = await client.post(
                self.base_url + settle_path,
                content=body_str,
                headers=self._signed_headers("POST", settle_path, body_str),
            )
            s_data = s_resp.json() if s_resp.content else {}
            if not s_resp.is_success or not s_data.get("success"):
                reason = s_data.get("errorReason") or f"HTTP {s_resp.status_code}"
                raise PaymentGatewayError(
                    "B402_SETTLE_UNCERTAIN",
                    f"x402 链上结算未确认，拒绝交付，请核对结算状态：{reason}",
                    402,
                )

            settled_tx = str(s_data.get("transaction") or "")
            return {
                "settled": True,
                "sandbox_mode": False,
                "payer_wallet": resolved_payer,
                "agent_id_name": "Verified .ai Holder" if has_agent_id else "",
                "tx_hash": settled_tx,
                "network": "eip155:56",
            }

    async def verify_and_settle(
        self,
        *,
        order: dict[str, Any],
        signature: str,
        payment_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_sig = signature.strip()
        if not clean_sig or len(clean_sig) < 10:
            raise PaymentGatewayError(
                "INVALID_PAYMENT_SIGNATURE", "缺少有效的钱包支付签名或交易哈希。", 422
            )

        if self.sandbox_mode:
            digest = hashlib.sha256(
                f"sandbox:{order['id']}:{order['payer_wallet']}:{clean_sig}".encode()
            ).hexdigest()
            return {
                "settled": True,
                "sandbox_mode": True,
                "tx_hash": f"0x{digest}",
                "network": "eip155:56",
            }

        if not is_valid_evm_address(self.payee_address) or (
            self.payee_address == DEFAULT_SANDBOX_PAYEE
        ):
            raise PaymentGatewayError(
                "PAYEE_ADDRESS_MISSING",
                "尚未配置平台正式收款钱包地址（MEMO_VAULT_PAYEE_ADDRESS）。",
                503,
            )

        # Standard BNB Smart Chain direct ERC-20 USDC transfer verification (no B402 whitelist needed!)
        if not self.enable_b402:
            if not TX_HASH_RE.match(clean_sig):
                raise PaymentGatewayError(
                    "INVALID_TX_HASH", "请提交有效的 BNB Chain 交易哈希（0x...）。", 422
                )
            await self._verify_bsc_usdc_transfer_tx(
                tx_hash=clean_sig,
                expected_payer=str(order["payer_wallet"]),
                expected_payee=self.payee_address,
                expected_amount_usdc=float(order["amount_usdc"]),
            )
            return {
                "settled": True,
                "sandbox_mode": False,
                "tx_hash": clean_sig,
                "network": "eip155:56",
            }

        if not (self.api_key and self.secret_key):
            raise PaymentGatewayError(
                "BINANCE_API_KEY_MISSING",
                "尚未配置 Binance Web3 API 密钥（MEMO_VAULT_BINANCE_API_KEY / SECRET_KEY）。",
                503,
            )

        requirements = json.loads(order["requirements_json"])
        b402_body = {
            "x402Version": 2,
            "paymentPayload": payment_payload
            or {
                "x402Version": 2,
                "accepted": requirements["accepts"][0],
                "payload": {"signature": clean_sig},
            },
            "paymentRequirements": requirements,
        }
        verify_path = "/build/papi/v2/b402/verify"
        settle_path = "/build/papi/v2/b402/settle"
        body_str = json.dumps(b402_body, separators=(",", ":"))

        async with httpx.AsyncClient(timeout=20.0) as client:
            v_resp = await client.post(
                self.base_url + verify_path,
                content=body_str,
                headers=self._signed_headers("POST", verify_path, body_str),
            )
            if not v_resp.is_success:
                raise PaymentGatewayError(
                    "B402_VERIFY_FAILED",
                    f"Binance Web3 支付验签未通过 (HTTP {v_resp.status_code})。",
                    402,
                )
            s_resp = await client.post(
                self.base_url + settle_path,
                content=body_str,
                headers=self._signed_headers("POST", settle_path, body_str),
            )
            s_data = s_resp.json() if s_resp.content else {}
            if not s_resp.is_success or not s_data.get("success"):
                reason = s_data.get("errorReason") or f"HTTP {s_resp.status_code}"
                raise PaymentGatewayError(
                    "B402_SETTLE_FAILED",
                    f"链上支付结算未完成：{reason}",
                    402,
                )
            tx_hash = str(s_data.get("transaction") or "")
            return {
                "settled": True,
                "sandbox_mode": False,
                "tx_hash": tx_hash,
                "network": "eip155:56",
            }


    async def _verify_bsc_usdc_transfer_tx(
        self,
        *,
        tx_hash: str,
        expected_payer: str,
        expected_payee: str,
        expected_amount_usdc: float,
    ) -> None:
        """Poll BSC JSON-RPC for transaction receipt and verify exact ERC-20 USDC Transfer log."""
        import asyncio

        min_wei = int(round(expected_amount_usdc * 1_000_000)) * (10**12)
        payer_topic = "0x" + expected_payer.lower().removeprefix("0x").rjust(64, "0")
        payee_topic = "0x" + expected_payee.lower().removeprefix("0x").rjust(64, "0")

        receipt: dict[str, Any] | None = None
        async with httpx.AsyncClient(timeout=8.0) as client:
            for _ in range(12):
                resp = await client.post(
                    self.bsc_rpc_url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "eth_getTransactionReceipt",
                        "params": [tx_hash],
                    },
                )
                receipt = resp.json().get("result")
                if receipt is not None:
                    break
                await asyncio.sleep(1.5)

        if not receipt:
            raise PaymentGatewayError(
                "TX_NOT_CONFIRMED",
                "链上交易尚未打包确认，请稍等几秒后重试。",
                402,
            )
        if receipt.get("status") != "0x1":
            raise PaymentGatewayError(
                "TX_REVERTED", "链上支付交易执行失败。", 402
            )

        for log in receipt.get("logs") or []:
            if (
                str(log.get("address", "")).lower()
                not in BSC_STABLECOIN_CONTRACTS
            ):
                continue
            topics = [str(t).lower() for t in (log.get("topics") or [])]
            if (
                len(topics) >= 3
                and topics[0] == ERC20_TRANSFER_TOPIC
                and topics[1] == payer_topic
                and topics[2] == payee_topic
            ):
                transferred_wei = int(log.get("data", "0x0"), 16)
                if transferred_wei >= min_wei:
                    return

        raise PaymentGatewayError(
            "TRANSFER_LOG_MISMATCH",
            "未在交易回执中检测到匹配的 BNB Chain USDC 收款记录。",
            402,
        )
