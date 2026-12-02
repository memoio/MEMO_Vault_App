"""MEMO contract quotes and receipt verification using the pinned ethers runtime."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

BRIDGE = Path(__file__).resolve().parents[4] / "contracts" / "bridge.mjs"


def enabled() -> bool:
    return os.environ.get("MEMO_VAULT_PAYMENT_MODE") == "contract"


async def bridge(action: str, **payload) -> dict:
    process = await asyncio.create_subprocess_exec(
        "node",
        str(BRIDGE),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(
                json.dumps(
                    {
                        "action": action,
                        "rpc": os.environ["MEMO_VAULT_CONTRACT_RPC_URL"],
                        **payload,
                    }
                ).encode()
            ),
            timeout=20,
        )
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    if process.returncode:
        raise ValueError(stderr.decode()[:500])
    return json.loads(stdout)


def config(kind: str) -> dict:
    contract_key = (
        "MEMO_VAULT_PAYMENT_CONTRACT"
        if kind == "pack"
        else "MEMO_VAULT_REGISTRATION_CONTRACT"
    )
    required = [
        "MEMO_VAULT_CONTRACT_RPC_URL",
        "MEMO_VAULT_CONTRACT_CHAIN_ID",
        contract_key,
    ]
    missing = [key for key in required if not os.environ.get(key, "").strip()]
    if missing:
        raise ValueError(
            "MEMO 合约付款尚未配置。请在合约部署后配置 " + ", ".join(missing)
        )
    return {
        "chainId": int(os.environ["MEMO_VAULT_CONTRACT_CHAIN_ID"]),
        "contract": os.environ[contract_key],
        "confirmations": int(os.environ.get("MEMO_VAULT_CONTRACT_CONFIRMATIONS", "1")),
    }


async def quote(kind: str, payer: str, previous: dict | None = None) -> dict:
    configuration = config(kind)
    if not os.environ.get("MEMO_VAULT_ORDER_SIGNER_KEY", "").strip():
        raise ValueError(
            "MEMO 合约账单签名服务尚未配置，请由部署负责人在后端配置订单签名密钥。"
        )
    if previous and any(
        previous[key] != value
        for key, value in configuration.items()
        if key in ("chainId", "contract")
    ):
        raise ValueError("Invoice deployment changed")
    return await bridge(
        "quote",
        kind=kind,
        payer=payer,
        previous=previous,
        key=os.environ["MEMO_VAULT_ORDER_SIGNER_KEY"],
        **configuration,
    )


async def verify(quotation: dict, tx_hash: str) -> dict:
    # Reject invoices issued for a different deployment.
    expected = {**quotation, **config(quotation["kind"])}
    if any(expected[key] != quotation[key] for key in ("chainId", "contract")):
        raise ValueError("Invoice deployment changed")
    return await bridge(
        "verify", chainId=expected["chainId"], txHash=tx_hash, expected=expected
    )
