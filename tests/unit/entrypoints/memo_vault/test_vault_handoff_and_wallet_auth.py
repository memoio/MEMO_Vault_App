"""Unit tests for MEMO Vault handoff code exchange, wallet sign-in, and space mapping."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from everos.component.utils.datetime import get_utc_now
from everos.entrypoints.memo_vault import auth
from everos.entrypoints.memo_vault.auth import OwnerSecurity, install_owner_security
from everos.entrypoints.memo_vault.storage import VaultStore


def _build_app(tmp_path: Path) -> FastAPI:
    store = VaultStore(tmp_path)
    store.initialize()
    app = FastAPI()
    app.state.vault_store = store
    app.state.owner_security = OwnerSecurity(
        tmp_path, store=store, allowed_origins=["http://vault.test"]
    )
    install_owner_security(app)

    @app.get("/api/v1/protected")
    async def protected_read():
        return {"ok": True}

    @app.post("/api/v1/protected")
    async def protected_write():
        return {"written": True}

    return app


def _sign_with_hardhat_wallet(message: str, private_key: str) -> tuple[str, str]:
    contracts_dir = Path(__file__).resolve().parents[4] / "contracts"
    script = (
        'import { Wallet } from "ethers";'
        'let input=""; for await (const c of process.stdin) input+=c;'
        'const {key, message} = JSON.parse(input);'
        'const w = new Wallet(key);'
        'const signature = await w.signMessage(message);'
        'process.stdout.write(JSON.stringify({address: w.address.toLowerCase(), signature}));'
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=str(contracts_dir),
        input=json.dumps({"key": private_key, "message": message}),
        text=True,
        capture_output=True,
        check=True,
        timeout=15,
    )
    data = json.loads(proc.stdout)
    return data["address"], data["signature"]


@pytest.mark.asyncio
async def test_handoff_exchange_creates_and_reuses_space_and_replaces_old_cookie(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    monkeypatch.setenv(
        "MEMO_VAULT_DATABE_HANDOFF_EXCHANGE_URL",
        "http://databe.test/v2/auth/vault/handoff/exchange",
    )
    monkeypatch.setenv("MEMO_VAULT_DATABE_HANDOFF_SECRET", "shared-secret")
    monkeypatch.setenv("MEMO_VAULT_HANDOFF_ORIGIN", "http://vault.test")

    app = _build_app(tmp_path)

    consumed: set[str] = set()

    def databe_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-Vault-Handoff-Secret") == "shared-secret"
        payload = json.loads(request.content.decode())
        assert payload["target_origin"] == "http://vault.test"
        code = payload["code"]
        if code == "vhc_expired":
            return httpx.Response(
                410,
                json={"success": False, "error_code": "HANDOFF_CODE_EXPIRED", "error": "expired"},
            )
        if code in consumed:
            return httpx.Response(
                409,
                json={"success": False, "error_code": "HANDOFF_CODE_USED", "error": "used"},
            )
        if code == "vhc_user_a":
            consumed.add(code)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "auth_env": "https://test-data-be-v2.memolabs.net",
                        "uid": "uid-A",
                        "verified_wallet": "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                        "verified_email": "",
                        "display_name": "User A",
                    },
                },
            )
        if code in {"vhc_user_b_1", "vhc_user_b_2"}:
            consumed.add(code)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "auth_env": "https://test-data-be-v2.memolabs.net",
                        "uid": "uid-B",
                        "verified_wallet": "",
                        "verified_email": "userb@example.com",
                        "display_name": "User B",
                    },
                },
            )
        return httpx.Response(
            401,
            json={"success": False, "error_code": "HANDOFF_CODE_INVALID", "error": "invalid"},
        )

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        auth.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(**kwargs)
        if "transport" in kwargs
        else real_async_client(
            transport=httpx.MockTransport(databe_handler), **kwargs
        ),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://vault.test",
        headers={"Origin": "http://vault.test"},
    ) as client:
        # 1. User A signs in via handoff -> creates space automatically
        res_a = await client.post(
            "/api/v1/auth/handoff/exchange", json={"code": "vhc_user_a"}
        )
        assert res_a.status_code == 200, res_a.text
        body_a = res_a.json()
        assert body_a["authenticated"] is True
        user_a_id = body_a["user"]["id"]
        space_a = app.state.vault_store.user_space(user_a_id)
        assert body_a["identities"]["wallet_addresses"] == [
            "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        ]

        # Replay of consumed code is rejected
        replay = await client.post(
            "/api/v1/auth/handoff/exchange", json={"code": "vhc_user_a"}
        )
        assert replay.status_code == 409
        assert replay.json()["detail"]["code"] == "HANDOFF_CODE_USED"

        # Expired code is rejected
        expired = await client.post(
            "/api/v1/auth/handoff/exchange", json={"code": "vhc_expired"}
        )
        assert expired.status_code == 410
        assert expired.json()["detail"]["code"] == "HANDOFF_CODE_EXPIRED"

        # 2. Browser still has A's cookie; User B exchanges code -> replaces cookie with B
        res_b = await client.post(
            "/api/v1/auth/handoff/exchange", json={"code": "vhc_user_b_1"}
        )
        assert res_b.status_code == 200, res_b.text
        body_b = res_b.json()
        user_b_id = body_b["user"]["id"]
        assert user_b_id != user_a_id
        space_b = app.state.vault_store.user_space(user_b_id)
        assert space_b != space_a

        # Old tab carrying A's X-Vault-User header is rejected with 401 ACCOUNT_CHANGED
        stale_tab = await client.get(
            "/api/v1/protected", headers={"X-Vault-User": user_a_id}
        )
        assert stale_tab.status_code == 401
        assert stale_tab.json()["detail"]["code"] == "ACCOUNT_CHANGED"

        # Subsequent handoff for B maps to the exact same space
        res_b2 = await client.post(
            "/api/v1/auth/handoff/exchange", json={"code": "vhc_user_b_2"}
        )
        assert res_b2.status_code == 200
        assert res_b2.json()["user"]["id"] == user_b_id


@pytest.mark.asyncio
async def test_wallet_challenge_verify_unifies_space_with_handoff_and_blocks_replay(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    monkeypatch.setenv(
        "MEMO_VAULT_DATABE_HANDOFF_EXCHANGE_URL",
        "http://databe.test/v2/auth/vault/handoff/exchange",
    )
    monkeypatch.setenv("MEMO_VAULT_DATABE_HANDOFF_SECRET", "shared-secret")
    monkeypatch.setenv("MEMO_VAULT_HANDOFF_ORIGIN", "http://vault.test")

    app = _build_app(tmp_path)
    # Hardhat account #0 test key (publicly known deterministic test key)
    test_key = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
    wallet_addr, _ = _sign_with_hardhat_wallet("probe", test_key)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://vault.test",
        headers={"Origin": "http://vault.test"},
    ) as client:
        # 1. Request wallet challenge
        ch_resp = await client.post(
            "/api/v1/auth/wallet/challenge",
            json={"wallet_address": wallet_addr},
        )
        assert ch_resp.status_code == 200, ch_resp.text
        ch = ch_resp.json()
        assert ch["wallet_address"] == wallet_addr
        assert ch["origin"] == "http://vault.test"

        # 2. Sign with EIP-191 personal_sign and verify via real contracts/bridge.mjs
        _, signature = _sign_with_hardhat_wallet(ch["message"], test_key)
        verify_resp = await client.post(
            "/api/v1/auth/wallet/verify",
            json={
                "wallet_address": wallet_addr,
                "nonce": ch["nonce"],
                "signature": signature,
            },
        )
        assert verify_resp.status_code == 200, verify_resp.text
        wallet_user_id = verify_resp.json()["user"]["id"]
        wallet_space = app.state.vault_store.user_space(wallet_user_id)

        # Replay of the same challenge is rejected
        replay = await client.post(
            "/api/v1/auth/wallet/verify",
            json={
                "wallet_address": wallet_addr,
                "nonce": ch["nonce"],
                "signature": signature,
            },
        )
        assert replay.status_code == 409
        assert replay.json()["detail"]["code"] == "WALLET_CHALLENGE_USED"

        # Wrong signature rejected
        ch2 = (
            await client.post(
                "/api/v1/auth/wallet/challenge",
                json={"wallet_address": wallet_addr},
            )
        ).json()
        other_key = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
        _, bad_sig = _sign_with_hardhat_wallet(ch2["message"], other_key)
        bad_verify = await client.post(
            "/api/v1/auth/wallet/verify",
            json={
                "wallet_address": wallet_addr,
                "nonce": ch2["nonce"],
                "signature": bad_sig,
            },
        )
        assert bad_verify.status_code == 401
        assert bad_verify.json()["detail"]["code"] == "WALLET_SIGNATURE_INVALID"

        # 3. Now sign in via DataDID handoff for the same verified wallet (plus verified email)
        real_async_client = httpx.AsyncClient
        monkeypatch.setattr(
            auth.httpx,
            "AsyncClient",
            lambda **kwargs: real_async_client(**kwargs)
            if "transport" in kwargs
            else real_async_client(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        200,
                        json={
                            "success": True,
                            "data": {
                                "auth_env": "https://data-be.metamemo.one",
                                "uid": "uid-same-wallet",
                                "verified_wallet": wallet_addr,
                                "verified_email": "linked@example.com",
                                "display_name": "Linked Wallet",
                            },
                        },
                    )
                ),
                **kwargs,
            ),
        )
        handoff_resp = await client.post(
            "/api/v1/auth/handoff/exchange", json={"code": "vhc_same_wallet"}
        )
        assert handoff_resp.status_code == 200, handoff_resp.text
        assert handoff_resp.json()["user"]["id"] == wallet_user_id
        assert app.state.vault_store.user_space(handoff_resp.json()["user"]["id"]) == wallet_space


@pytest.mark.asyncio
async def test_identity_conflict_preserves_both_spaces_and_concurrent_first_login_is_atomic(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    monkeypatch.setenv(
        "MEMO_VAULT_DATABE_HANDOFF_EXCHANGE_URL",
        "http://databe.test/v2/auth/vault/handoff/exchange",
    )
    monkeypatch.setenv("MEMO_VAULT_DATABE_HANDOFF_SECRET", "shared-secret")
    monkeypatch.setenv("MEMO_VAULT_HANDOFF_ORIGIN", "http://vault.test")

    app = _build_app(tmp_path)
    store: VaultStore = app.state.vault_store

    # Create two separate historical Vault spaces: one by email, one by wallet
    email_user = store.create_email_user(
        email="conflict@example.com",
        password_hash=auth.hash_password("Password123"),
        display_name="conflict",
        created_at=get_utc_now().isoformat(),
    )
    wallet_user = store.resolve_or_create_external_user(
        verified_wallet="0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    )
    space_email = store.user_space(email_user["id"])
    space_wallet = store.user_space(wallet_user["id"])
    assert space_email != space_wallet

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        auth.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(**kwargs)
        if "transport" in kwargs
        else real_async_client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "auth_env": "https://data-be.metamemo.one",
                            "uid": "uid-conflict",
                            "verified_wallet": "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                            "verified_email": "conflict@example.com",
                            "display_name": "Conflict",
                        },
                    },
                )
            ),
            **kwargs,
        ),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://vault.test",
        headers={"Origin": "http://vault.test"},
    ) as client:
        conflict_resp = await client.post(
            "/api/v1/auth/handoff/exchange", json={"code": "vhc_conflict"}
        )
        assert conflict_resp.status_code == 409
        assert conflict_resp.json()["detail"]["code"] == "IDENTITY_SPACE_CONFLICT"

    # Both original spaces remain completely intact and unmerged
    assert store.user_space(email_user["id"]) == space_email
    assert store.user_space(wallet_user["id"]) == space_wallet
    assert store.get_user_identities(email_user["id"])["datadid_links"] == []
    assert store.get_user_identities(wallet_user["id"])["datadid_links"] == []

    # Concurrent first-time login creates exactly one Vault user & space
    results = await asyncio.gather(
        *(
            asyncio.to_thread(
                store.resolve_or_create_external_user,
                auth_env="https://data-be.metamemo.one",
                external_uid="uid-concurrent",
                verified_wallet="0xcccccccccccccccccccccccccccccccccccccccc",
            )
            for _ in range(5)
        )
    )
    assert len({r["id"] for r in results}) == 1
    assert len({store.user_space(r["id"]) for r in results}) == 1
