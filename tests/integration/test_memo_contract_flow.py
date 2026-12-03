"""Local EVM + real Vault routes. Requires contracts npm ci, uses no real funds."""

import asyncio
import json
import os
import socket
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from everos.entrypoints.memo_vault import auth, contract_payment
from everos.entrypoints.memo_vault.auth import OwnerSecurity, install_owner_security
from everos.entrypoints.memo_vault.external_app import create_external_app
from everos.entrypoints.memo_vault.gateway_runtime import configure_gateway
from everos.entrypoints.memo_vault.routes import billing, exports, grants, projects
from everos.entrypoints.memo_vault.storage import VaultStore
from everos.entrypoints.memo_vault_mcp.server import GatewayMcpClient
from tests.unit.test_entrypoints.test_api.test_routes.test_memo_vault_exports import (
    FakeAdapter,
    _seed_confirmed,
)
from tests.unit.test_entrypoints.test_memo_vault_billing import (
    _create_and_deliver_pack,
    _register_owner,
)

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "contracts"


@pytest.fixture(scope="module")
def chain():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    rpc = f"http://127.0.0.1:{port}"
    with open(os.devnull, "w") as log:
        process = subprocess.Popen(
            [
                "node",
                "node_modules/hardhat/internal/cli/cli.js",
                "node",
                "--port",
                str(port),
            ],
            cwd=CONTRACTS,
            stdout=log,
            stderr=log,
        )
        try:
            for _ in range(100):
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        break
                except OSError:
                    if process.poll() is not None:
                        raise RuntimeError("Local chain failed to start") from None
                    time.sleep(0.1)
            deployed = subprocess.run(
                ["node", "test/local-fixture.mjs", rpc],
                cwd=CONTRACTS,
                capture_output=True,
                text=True,
                check=True,
            )
            yield {"rpc": rpc, **json.loads(deployed.stdout)}
        finally:
            process.terminate()
            process.wait(timeout=10)


@pytest.fixture
def runtime(tmp_path, monkeypatch, chain):
    for key, value in {
        "MEMO_VAULT_PUBLIC_DEMO": "0",
        "MEMO_VAULT_REQUIRE_PACK_PAYMENT": "0",
        "MEMO_VAULT_REQUIRE_MCP_DELIVERY_PAYMENT": "0",
        "MEMO_VAULT_PAYMENT_MODE": "contract",
        "MEMO_VAULT_CONTRACT_RPC_URL": chain["rpc"],
        "MEMO_VAULT_CONTRACT_CHAIN_ID": "31337",
        "MEMO_VAULT_PAYMENT_CONTRACT": chain["pack"],
        "MEMO_VAULT_REGISTRATION_CONTRACT": chain["registration"],
        "MEMO_VAULT_ORDER_SIGNER_KEY": chain["signerKey"],
        "MEMO_VAULT_BILLING_CURRENCY": "USDT",
        "MEMO_VAULT_PRICING_MODE": "per_call",
        "MEMO_VAULT_MCP_PRICE_PER_CALL": "0.0001",
    }.items():
        monkeypatch.setenv(key, value)
    store = VaultStore(tmp_path)
    store.initialize()
    adapter = FakeAdapter()
    adapter.records["personal"] = [
        _seed_confirmed(
            store,
            memory_id="contract_memory",
            everos_id="contract_core",
            project_id="personal",
            body="本地合约付款交付测试记忆",
        )
    ]
    owner = FastAPI()
    owner.state.vault_store = store
    owner.state.everos_adapter = adapter
    configure_gateway(owner, store, adapter)
    owner.state.owner_security = OwnerSecurity(
        tmp_path, store=store, allowed_origins=["http://vault.test"]
    )
    install_owner_security(owner)
    for route in [exports, grants, billing, projects]:
        owner.include_router(route.router, prefix="/api/v1")
    external = create_external_app(store=store, adapter=adapter)
    return store, owner, external


async def wallet(chain, quote, decline=False, balance_of=None):
    process = await asyncio.create_subprocess_exec(
        "node",
        "test/local-pay.mjs",
        cwd=CONTRACTS,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await process.communicate(
        json.dumps(
            {
                "rpc": chain["rpc"],
                "quote": quote,
                "decline": decline,
                "balanceOf": balance_of,
            }
        ).encode()
    )
    assert process.returncode == 0, err.decode()
    return json.loads(out)


async def grant_and_clients(owner, ext):
    csrf = await _register_owner(owner)
    assert (await owner.post("/api/v1/gateway/resume", headers=csrf)).status_code == 200
    return await _create_and_deliver_pack(
        owner,
        ext,
        csrf,
        subject="Contract Agent",
        project_id="personal",
        memory_id="contract_memory",
    )


@pytest.mark.asyncio
async def test_two_exports_decline_and_paid_delivery_retry(runtime, chain, monkeypatch):
    _, owner, external = runtime
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner), base_url="http://vault.test"
        ) as c,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=external), base_url="http://127.0.0.1"
        ) as ext,
    ):
        grant = await grant_and_clients(c, ext)
        monkeypatch.setenv("MEMO_VAULT_REQUIRE_MCP_DELIVERY_PAYMENT", "1")
        url = f"/api/v1/external/packs/{grant['pack_id']}/deliver"
        headers = {"Authorization": "Bearer " + grant["token"], "X-Vault-Client": "mcp"}
        info = await ext.get(
            f"/api/v1/external/packs/{grant['pack_id']}", headers=headers
        )
        assert info.status_code == 200, info.text
        assert info.json()["data"]["payment_info"]["token_contract"] == chain["token"]
        ids = []
        for index in range(2):
            response = await ext.post(
                url, headers=headers, json={"payer_address": chain["payer"]}
            )
            assert response.status_code == 402, response.text
            detail = response.json()["detail"]
            quote = detail["payment_requirements"]["memoContract"]
            ids.append(detail["order_id"])
            before = int(
                (await wallet(chain, quote, balance_of=chain["treasury"]))["balance"]
            )
            # Declining approval or final payment cannot deliver.
            assert (await wallet(chain, quote, decline=True))["declined"]
            assert (await wallet(chain, quote, decline="payment"))["declined"]
            refused = await ext.post(url, headers=headers, json={"order_id": ids[-1]})
            assert refused.status_code == 402
            assert (
                external.state.gateway_repository.get_payment_order(ids[-1])["status"]
                == "pending"
            )
            assert (
                int(
                    (await wallet(chain, quote, balance_of=chain["treasury"]))[
                        "balance"
                    ]
                )
                == before
            )
            tx = (await wallet(chain, quote))["txHash"]
            payload = {"order_id": ids[-1], "tx_hash": tx}
            if index == 1:
                service = external.state.gateway_service
                original = service.load_sources
                calls = 0

                async def flaky(scope, load_sources=original):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        raise RuntimeError("simulated paid delivery failure")
                    return await load_sources(scope)

                service.load_sources = flaky
                failed = await ext.post(url, headers=headers, json=payload)
                assert failed.status_code == 503, failed.text
                assert failed.json()["detail"]["code"] == "DELIVERY_RETRYABLE"
                service.load_sources = original
                payload = {"order_id": ids[-1]}
            mcp = GatewayMcpClient("http://127.0.0.1", grant["token"], http=ext)
            delivered = await mcp.request(f"/packs/{grant['pack_id']}/deliver", payload)
            assert "error" not in delivered, delivered
            assert "本地合约付款交付测试记忆" in json.dumps(
                delivered, ensure_ascii=False
            )
            settled = external.state.gateway_repository.get_payment_order(ids[-1])
            assert settled["status"] == "delivered"
            assert settled["tx_hash"].lower() == tx.lower()
            assert int(
                (await wallet(chain, quote, balance_of=chain["treasury"]))["balance"]
            ) == before + int(quote["amount"])
        assert ids[0] != ids[1]


@pytest.mark.asyncio
async def test_registration_receipt_activation_and_free_login(
    runtime, chain, monkeypatch
):
    store, owner, _ = runtime

    async def exists(name):
        return True

    monkeypatch.setattr(auth, "lookup_agent_id", exists)
    real_client = httpx.AsyncClient

    def clients(*args, **kwargs):
        if "transport" not in kwargs:
            kwargs["transport"] = httpx.MockTransport(
                lambda request: httpx.Response(200, json={"address": chain["payer"]})
            )
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", clients)
    async with real_client(
        transport=httpx.ASGITransport(app=owner), base_url="http://vault.test"
    ) as c:
        # Existing email owner keeps legacy data; paid Agent ID receives a new space.
        owner_csrf = await _register_owner(c)
        project = await c.post(
            "/api/v1/projects",
            json={"name": "Email Owner Private", "parent_project_id": None},
            headers=owner_csrf,
        )
        assert project.status_code == 201, project.text
        application = await c.post(
            "/api/v1/auth/agent-id/register",
            json={"name": "amber123", "password": "LocalPassword123"},
        )
        assert application.status_code == 201, application.text
        registration_id = application.json()["registration_id"]
        body = {
            "registration_id": registration_id,
            "password": "LocalPassword123",
            "payer_address": chain["payer"],
        }
        wrong = await c.post(
            "/api/v1/auth/agent-id/payment",
            json={**body, "password": "WrongPassword123"},
        )
        assert wrong.status_code == 401
        response = await c.post("/api/v1/auth/agent-id/payment", json=body)
        assert response.status_code == 200, response.text
        quote = response.json()["payment"]
        renewed = await contract_payment.quote(
            "registration", chain["payer"], previous=quote
        )
        assert renewed["orderId"] == quote["orderId"]
        assert renewed["amount"] == quote["amount"]
        assert renewed["payer"] == quote["payer"]
        # A Pack receipt cannot activate registration.
        pack_quote = await contract_payment.quote("pack", chain["payer"])
        bad_tx = (await wallet(chain, pack_quote))["txHash"]
        rejected = await c.post(
            "/api/v1/auth/agent-id/complete", json={**body, "tx_hash": bad_tx}
        )
        assert rejected.status_code == 409, rejected.text
        assert (
            store.get_agent_registration(registration_id)["status"] == "pending_payment"
        )
        tx = (await wallet(chain, quote))["txHash"]
        completed = await c.post(
            "/api/v1/auth/agent-id/complete", json={**body, "tx_hash": tx}
        )
        assert completed.status_code == 200, completed.text
        claim = completed.json()["memo_agent_claim"]
        assert claim == {
            "wallet_address": chain["payer"].lower(),
            "memo_agent_id": completed.json()["user"]["id"],
            "tx_hash": tx.lower(),
        }
        balance = (await wallet(chain, quote, balance_of=chain["payer"]))["balance"]
        visible = await c.get("/api/v1/projects")
        assert visible.status_code == 200, visible.text
        assert all(
            row["name"] != "Email Owner Private"
            for row in visible.json()["data"]["projects"]
        )
        assert store.get_agent_registration(registration_id)["status"] == "active"
        again = await c.post(
            "/api/v1/auth/agent-id/complete", json={**body, "tx_hash": tx}
        )
        assert again.status_code == 200, again.text
        login = await c.post(
            "/api/v1/auth/login",
            json={"email": "amber123.ai", "password": "LocalPassword123"},
        )
        assert login.status_code == 200, login.text
        assert login.json()["memo_agent_claim"] == claim
        assert again.json()["memo_agent_claim"] == claim
        assert (await c.get("/api/v1/auth/session")).json()["memo_agent_claim"] == claim
        assert (await c.post("/api/v1/auth/agent-id/payment", json=body)).status_code == 409
        assert (await wallet(chain, quote, balance_of=chain["payer"]))["balance"] == balance



@pytest.mark.asyncio
async def test_revoke_between_payment_verification_and_delivery(
    runtime, chain, monkeypatch
):
    _, owner, external = runtime
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner), base_url="http://vault.test"
        ) as c,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=external), base_url="http://127.0.0.1"
        ) as ext,
    ):
        grant = await grant_and_clients(c, ext)
        monkeypatch.setenv("MEMO_VAULT_REQUIRE_MCP_DELIVERY_PAYMENT", "1")
        url = f"/api/v1/external/packs/{grant['pack_id']}/deliver"
        headers = {"Authorization": "Bearer " + grant["token"], "X-Vault-Client": "mcp"}
        response = await ext.post(
            url, headers=headers, json={"payer_address": chain["payer"]}
        )
        detail = response.json()["detail"]
        tx = (await wallet(chain, detail["payment_requirements"]["memoContract"]))[
            "txHash"
        ]
        original = contract_payment.verify

        async def verify_then_revoke(quote, tx_hash):
            proof = await original(quote, tx_hash)
            external.state.gateway_repository.revoke(grant["id"])
            return proof

        monkeypatch.setattr(contract_payment, "verify", verify_then_revoke)
        denied = await ext.post(
            url, headers=headers, json={"order_id": detail["order_id"], "tx_hash": tx}
        )
        assert denied.status_code == 403, denied.text
        assert denied.json()["detail"]["code"] == "DELIVERY_DENIED_AFTER_PAYMENT"
        saved = external.state.gateway_repository.get_payment_order(detail["order_id"])
        assert saved["status"] == "settled_undelivered"
        assert saved["tx_hash"].lower() == tx.lower()


@pytest.mark.asyncio
async def test_contract_mode_missing_deployment_never_falls_back(
    runtime, chain, monkeypatch
):
    _, owner, external = runtime
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner), base_url="http://vault.test"
        ) as c,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=external), base_url="http://127.0.0.1"
        ) as ext,
    ):
        grant = await grant_and_clients(c, ext)
        monkeypatch.setenv("MEMO_VAULT_REQUIRE_MCP_DELIVERY_PAYMENT", "1")
        monkeypatch.delenv("MEMO_VAULT_PAYMENT_CONTRACT")
        headers = {"Authorization": "Bearer " + grant["token"], "X-Vault-Client": "mcp"}
        url = f"/api/v1/external/packs/{grant['pack_id']}/deliver"
        response = await ext.post(
            url, headers=headers, json={"payer_address": chain["payer"]}
        )
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "CONTRACT_QUOTE_FAILED"
        assert "MEMO_VAULT_PAYMENT_CONTRACT" in response.json()["detail"]["message"]
        # An old x402 signature cannot activate another settlement route.
        response = await ext.post(
            url, headers=headers, json={"payment_signature": "legacy-signature"}
        )
        assert response.status_code == 402, response.text
        assert response.json()["detail"]["mode"] == "memo_contract"
        legacy_order = response.json()["detail"]["order_id"]
        repository = external.state.gateway_repository
        repository.settle_qr_payment_order(
            legacy_order,
            payer_wallet=chain["payer"],
            agent_id_name="Test holder",
            tx_hash="0x" + "99" * 32,
            is_sandbox=False,
        )
        blocked = await ext.post(url, headers=headers, json={})
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["detail"]["code"] == "LEGACY_PAYMENT_REVIEW"
        assert repository.get_payment_order(legacy_order)["status"] == "settled"
