"""Offline EIP-191 personal_sign signature verification via the pinned ethers bridge."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

BRIDGE = Path(__file__).resolve().parents[4] / "contracts" / "bridge.mjs"


class WalletSignatureError(ValueError):
    """Raised when an EIP-191 wallet signature cannot be verified."""


async def verify_wallet_signature(message: str, signature: str) -> str:
    """Recover and return the lowercase EVM address for an EIP-191 personal_sign signature."""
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
                        "action": "verifyMessage",
                        "message": message,
                        "signature": signature,
                    }
                ).encode("utf-8")
            ),
            timeout=5,
        )
    except TimeoutError as exc:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise WalletSignatureError("Wallet signature verification timed out") from exc
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise

    if process.returncode:
        detail = stderr.decode("utf-8", errors="replace").strip()[:300]
        raise WalletSignatureError(detail or "Invalid wallet signature")

    try:
        payload = json.loads(stdout.decode("utf-8"))
        address = str(payload.get("address", "")).strip()
    except (ValueError, TypeError) as exc:
        raise WalletSignatureError("Invalid verifier output") from exc

    if not address.startswith("0x") or len(address) != 42:
        raise WalletSignatureError("Recovered wallet address is invalid")
    return address.lower()
