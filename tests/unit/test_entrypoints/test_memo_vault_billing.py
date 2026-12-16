"""Unit tests for MCP Memory Pack billing recording, hierarchical project filtering, and pagination."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from everos.entrypoints.memo_vault.auth import OwnerSecurity, install_owner_security
from everos.entrypoints.memo_vault.binance_web3_client import (
    BSC_AGENT_ID_CONTRACT,
    BSC_USDC_CONTRACT,
    ERC20_TRANSFER_TOPIC,
)
from everos.entrypoints.memo_vault.external_app import create_external_app
from everos.entrypoints.memo_vault.gateway_runtime import configure_gateway
from everos.entrypoints.memo_vault.qr_svg import (
    build_qr_matrix,
    generate_qr_svg_data_url,
)
from everos.entrypoints.memo_vault.routes import billing, exports, grants
from everos.entrypoints.memo_vault.storage import VaultStore
from everos.infra.memo_vault_gateway import GatewayRepository
from tests.unit.test_entrypoints.test_api.test_routes.test_memo_vault_exports import (
    FakeAdapter,
    _seed_confirmed,
)


async def _register_owner(client: httpx.AsyncClient) -> dict[str, str]:
    resp = await client.post(
        "/api/v1/auth/register",
        json={"email": "owner@example.com", "password": "OwnerPassword123"},
        headers={"Origin": "http://vault.test"},
    )
    assert resp.status_code == 201
    return {"X-Vault-CSRF": resp.json()["csrf_token"]}


async def _create_and_deliver_pack(
    owner_client: httpx.AsyncClient,
    ext_client: httpx.AsyncClient,
    csrf_headers: dict[str, str],
    *,
    subject: str,
    project_id: str,
    memory_id: str,
    transport: str = "mcp",
    fmt: str = "vault-memory/1",
) -> dict:
    config = {
        "namespaces": [project_id],
        "kinds": ["fact", "episode", "profile"],
        "format": fmt,
        "evidence_mode": "none",
        "token_budget": 4000,
        "memory_ids": [memory_id],
    }
    preview = await owner_client.post(
        "/api/v1/packs/preview",
        json=config,
        headers=csrf_headers,
    )
    assert preview.status_code == 200, preview.text
    pdata = preview.json()["data"]
    draft = await owner_client.post(
        "/api/v1/grants/pack-drafts",
        json={
            **config,
            "preview_sha256": pdata["preview_sha256"],
            "preview_generated_at": pdata["generated_at"],
            "delivery_action": "download",
            "confirm_unrecoverable_transfer": True,
        },
        headers=csrf_headers,
    )
    assert draft.status_code == 200, draft.text
    draft_data = draft.json()["data"]
    draft_id = draft_data["draft_id"]

    created = await owner_client.post(
        "/api/v1/grants",
        json={
            "subject": subject,
            "purpose": "billing test",
            "mode": "approved_pack",
            "project_ids": draft_data["project_ids"],
            "kinds": ["fact", "episode", "profile"],
            "operations": ["get_pack_info", "read_memory_pack"],
            "draft_id": draft_id,
            "confirm_transfer": True,
        },
        headers=csrf_headers,
    )
    assert created.status_code == 200, created.text
    grant = created.json()["data"]

    headers = {"Authorization": "Bearer " + grant["token"]}
    if transport == "mcp":
        headers["X-Vault-Client"] = "mcp"
    delivered = await ext_client.post(
        f"/api/v1/external/packs/{grant['pack_id']}/deliver",
        headers=headers,
    )
    assert delivered.status_code == 200, delivered.text
    return grant


@pytest.mark.asyncio
async def test_mcp_pack_billing_records_hierarchy_search_and_pagination(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    monkeypatch.setenv("MEMO_VAULT_REQUIRE_PACK_PAYMENT", "0")
    monkeypatch.setenv("MEMO_VAULT_PAYMENT_SANDBOX", "1")
    monkeypatch.setenv("MEMO_VAULT_MCP_PRICE_PER_1K_TOKENS", "0.005")
    monkeypatch.setenv("MEMO_VAULT_BILLING_CURRENCY", "USDC")

    store = VaultStore(tmp_path)
    store.initialize()

    # Build hierarchical project spaces:
    # /个人空间 (personal)
    #   ├── /个人空间/研发中心 (eng)
    #   │     └── /个人空间/研发中心/EverOS (everos_sub)
    #   └── /个人空间/市场部 (mkt)
    eng = store.create_project(name="研发中心", parent_project_id="personal")
    everos_sub = store.create_project(
        name="EverOS", parent_project_id=str(eng["project_id"])
    )
    mkt = store.create_project(name="市场部", parent_project_id="personal")

    adapter = FakeAdapter()
    adapter.records[str(eng["project_id"])] = [
        _seed_confirmed(
            store,
            memory_id="m_eng",
            everos_id="core_eng",
            project_id=str(eng["project_id"]),
            body="研发中心架构规范：所有外部网关调用必须经过原子审计与计费落库。",
        )
    ]
    adapter.records[str(everos_sub["project_id"])] = [
        _seed_confirmed(
            store,
            memory_id="m_sub",
            everos_id="core_sub",
            project_id=str(everos_sub["project_id"]),
            body="EverOS 子项目记忆：使用 SQLite 共享存储实现跨进程实时读取。",
        )
    ]
    adapter.records[str(mkt["project_id"])] = [
        _seed_confirmed(
            store,
            memory_id="m_mkt",
            everos_id="core_mkt",
            project_id=str(mkt["project_id"]),
            body="市场部投放复盘：聚焦开发者社区与生态传播活动。",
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
    owner.include_router(exports.router, prefix="/api/v1")
    owner.include_router(grants.router, prefix="/api/v1")
    owner.include_router(billing.router, prefix="/api/v1")

    external = create_external_app(store=store, adapter=adapter)

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner), base_url="http://vault.test"
        ) as c,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=external), base_url="http://127.0.0.1"
        ) as ext,
    ):
        csrf = await _register_owner(c)
        assert (await c.post("/api/v1/gateway/resume", headers=csrf)).status_code == 200

        # 1) MCP export from parent project (eng)
        g_eng = await _create_and_deliver_pack(
            c,
            ext,
            csrf,
            subject="Claude 研发助手",
            project_id=str(eng["project_id"]),
            memory_id="m_eng",
            transport="mcp",
        )
        # A second delivery under the same grant has its own billing record.
        dup_deliver = await ext.post(
            f"/api/v1/external/packs/{g_eng['pack_id']}/deliver",
            headers={
                "Authorization": "Bearer " + g_eng["token"],
                "X-Vault-Client": "mcp",
            },
        )
        assert dup_deliver.status_code == 200

        # 2) MCP export from child project (everos_sub)
        await _create_and_deliver_pack(
            c,
            ext,
            csrf,
            subject="Cursor EverOS 助手",
            project_id=str(everos_sub["project_id"]),
            memory_id="m_sub",
            transport="mcp",
            fmt="markdown",
        )
        # 3) MCP export from sibling project (mkt)
        await _create_and_deliver_pack(
            c,
            ext,
            csrf,
            subject="市场内容助手",
            project_id=str(mkt["project_id"]),
            memory_id="m_mkt",
            transport="mcp",
        )
        # 4) API export (non-MCP) from eng
        await _create_and_deliver_pack(
            c,
            ext,
            csrf,
            subject="HTTP 自动化脚本",
            project_id=str(eng["project_id"]),
            memory_id="m_eng",
            transport="api",
        )

        # Revoke before deleting the reusable grant. Its billing records remain.
        assert (await c.delete(f"/api/v1/grants/{g_eng['id']}", headers=csrf)).status_code == 200
        assert (await c.delete(f"/api/v1/grants/{g_eng['id']}/permanent", headers=csrf)).status_code == 200

        # All 5 Memory Pack exports are unified under MCP billing
        res_p1 = (await c.get("/api/v1/billing/mcp-exports?page=1&page_size=2")).json()["data"]
        assert res_p1["pricing"] == {
            "unit_price_per_1k": 0.005,
            "currency": "USDC",
            "sandbox_mode": True,
        }
        assert res_p1["pagination"] == {"page": 1, "page_size": 2, "total": 5, "total_pages": 3}
        assert len(res_p1["items"]) == 2
        assert all(item["transport"] == "mcp" for item in res_p1["items"])
        assert res_p1["summary"]["total_calls"] == 5
        assert res_p1["summary"]["total_tokens"] > 0
        all_rows = (
            await c.get("/api/v1/billing/mcp-exports?page=1&page_size=10")
        ).json()["data"]["items"]
        assert all(row["transport"] == "mcp" for row in all_rows)
        assert res_p1["summary"]["total_cost"] == round(
            sum(round((row["estimated_tokens"] / 1000.0) * 0.005, 6) for row in all_rows),
            6,
        )

        # Page 2 returns remaining 2 records and preserves full summary
        res_p2 = (await c.get("/api/v1/billing/mcp-exports?page=2&page_size=2")).json()["data"]
        assert len(res_p2["items"]) == 2
        assert res_p2["summary"]["total_calls"] == 5
        assert res_p2["items"][-1]["grant_subject"] == "Claude 研发助手"

        # Hierarchical filter: eng with include_subprojects=true matches eng (3) + everos_sub (1) = 4 rows
        res_subtree = (
            await c.get(
                f"/api/v1/billing/mcp-exports?project_id={eng['project_id']}&include_subprojects=true"
            )
        ).json()["data"]
        assert res_subtree["summary"]["total_calls"] == 4
        subjects = {item["grant_subject"] for item in res_subtree["items"]}
        assert subjects == {"Claude 研发助手", "Cursor EverOS 助手", "HTTP 自动化脚本"}
        # Verify full hierarchical path is returned
        child_row = next(i for i in res_subtree["items"] if i["grant_subject"] == "Cursor EverOS 助手")
        assert child_row["project_names"] == ["/Personal Space/研发中心/EverOS"]

        # Hierarchical filter: eng with include_subprojects=false matches ONLY eng (3 rows)
        res_exact = (
            await c.get(
                f"/api/v1/billing/mcp-exports?project_id={eng['project_id']}&include_subprojects=false"
            )
        ).json()["data"]
        assert res_exact["summary"]["total_calls"] == 3
        assert {i["grant_subject"] for i in res_exact["items"]} == {
            "Claude 研发助手",
            "HTTP 自动化脚本",
        }

        # Root personal with include_subprojects=true matches all 5 rows
        res_root = (
            await c.get("/api/v1/billing/mcp-exports?project_id=personal&include_subprojects=true")
        ).json()["data"]
        assert res_root["summary"]["total_calls"] == 5

        # Search by grant subject (q)
        res_q = (await c.get("/api/v1/billing/mcp-exports?q=Cursor")).json()["data"]
        assert res_q["summary"]["total_calls"] == 1
        assert res_q["items"][0]["grant_subject"] == "Cursor EverOS 助手"

        # Date range filtering: future range returns 0
        res_future = (
            await c.get("/api/v1/billing/mcp-exports?start_date=2099-01-01&end_date=2099-12-31")
        ).json()["data"]
        assert res_future["summary"]["total_calls"] == 0
        assert res_future["items"] == []

        # Invalid date returns 422
        assert (
            await c.get("/api/v1/billing/mcp-exports?start_date=bad-date")
        ).status_code == 422



@pytest.mark.asyncio
async def test_sandbox_pre_grant_payment_lifecycle_and_replay_protection(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    monkeypatch.setenv("MEMO_VAULT_REQUIRE_PACK_PAYMENT", "1")
    monkeypatch.setenv("MEMO_VAULT_PAYMENT_SANDBOX", "1")
    monkeypatch.setenv("MEMO_VAULT_MCP_PRICE_PER_1K_TOKENS", "0.004")
    monkeypatch.setenv("MEMO_VAULT_BILLING_CURRENCY", "USDC")

    store = VaultStore(tmp_path)
    store.initialize()
    adapter = FakeAdapter()
    adapter.records["personal"] = [
        _seed_confirmed(
            store,
            memory_id="m_pay_1",
            everos_id="core_pay_1",
            project_id="personal",
            body="付费导出的核心记忆内容：测试按 Token 预付授权与防重放结算闭环。",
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
    owner.include_router(exports.router, prefix="/api/v1")
    owner.include_router(grants.router, prefix="/api/v1")
    owner.include_router(billing.router, prefix="/api/v1")

    external = create_external_app(store=store, adapter=adapter)
    wallet = "0x71C95911E9a5D330f4D621842EC243EE134389A2"

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner), base_url="http://vault.test"
        ) as c,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=external), base_url="http://127.0.0.1"
        ) as ext,
    ):
        csrf = await _register_owner(c)
        assert (await c.post("/api/v1/gateway/resume", headers=csrf)).status_code == 200

        # 1) Preview and create fixed Pack draft -> fee info returned
        config = {
            "namespaces": ["personal"],
            "kinds": ["fact", "episode", "profile"],
            "format": "markdown",
            "evidence_mode": "none",
            "token_budget": 4000,
            "memory_ids": ["m_pay_1"],
        }
        preview = (await c.post("/api/v1/packs/preview", json=config, headers=csrf)).json()["data"]
        draft_res = await c.post(
            "/api/v1/grants/pack-drafts",
            json={
                **config,
                "preview_sha256": preview["preview_sha256"],
                "preview_generated_at": preview["generated_at"],
                "delivery_action": "copy",
                "confirm_unrecoverable_transfer": True,
            },
            headers=csrf,
        )
        assert draft_res.status_code == 200, draft_res.text
        draft_data = draft_res.json()["data"]
        assert draft_data["require_payment"] is True
        assert draft_data["sandbox_mode"] is True
        assert draft_data["amount_usdc"] >= 0.001
        draft_id = draft_data["draft_id"]

        grant_payload = {
            "subject": "付费测试助手",
            "purpose": "pre-grant token payment",
            "mode": "approved_pack",
            "project_ids": draft_data["project_ids"],
            "kinds": ["fact", "episode", "profile"],
            "operations": ["get_pack_info", "read_memory_pack"],
            "draft_id": draft_id,
            "confirm_transfer": True,
        }

        # 2) Creating grant WITHOUT payment returns 402 and preserves draft
        unpaid = await c.post("/api/v1/grants", json=grant_payload, headers=csrf)
        assert unpaid.status_code == 402
        assert unpaid.json()["detail"]["code"] == "PAYMENT_REQUIRED"

        # 3) Check sandbox wallet status & prepare payment order
        w_status = await c.get(f"/api/v1/billing/wallet-status?address={wallet}")
        assert w_status.status_code == 200
        assert w_status.json()["data"]["sandbox_mode"] is True
        assert w_status.json()["data"]["has_agent_id"] is True

        prep = await c.post(
            "/api/v1/billing/pay/prepare",
            json={"draft_id": draft_id, "payer_address": wallet},
            headers=csrf,
        )
        assert prep.status_code == 200, prep.text
        order_id = prep.json()["data"]["order_id"]

        # Unsettled order still rejected with 402
        unsettled = await c.post(
            "/api/v1/grants",
            json={**grant_payload, "payment_order_id": order_id},
            headers=csrf,
        )
        assert unsettled.status_code == 402
        assert unsettled.json()["detail"]["code"] == "PAYMENT_NOT_SETTLED"

        # 4) Settle sandbox payment
        settled = await c.post(
            "/api/v1/billing/pay/settle",
            json={
                "order_id": order_id,
                "payer_address": wallet,
                "signature": "0xsandbox_signature_valid_test_12345",
            },
            headers=csrf,
        )
        assert settled.status_code == 200, settled.text
        tx_hash = settled.json()["data"]["tx_hash"]
        assert tx_hash.startswith("0x") and len(tx_hash) == 66

        # 5) Create grant with settled payment_order_id succeeds & immediately writes 'paid' billing row
        created = await c.post(
            "/api/v1/grants",
            json={**grant_payload, "payment_order_id": order_id},
            headers=csrf,
        )
        assert created.status_code == 200, created.text
        grant = created.json()["data"]
        assert grant["payment"]["tx_hash"] == tx_hash

        billing_before = (await c.get("/api/v1/billing/mcp-exports")).json()["data"]
        assert billing_before["summary"]["total_calls"] == 1
        assert billing_before["items"][0]["payment_status"] == "paid"
        assert billing_before["items"][0]["tx_hash"] == tx_hash
        assert billing_before["items"][0]["payer_wallet"] == wallet

        # 6) External MCP client delivers Pack smoothly -> billing row transitions to 'delivered' without duplicate
        delivered = await ext.post(
            f"/api/v1/external/packs/{grant['pack_id']}/deliver",
            headers={
                "Authorization": "Bearer " + grant["token"],
                "X-Vault-Client": "mcp",
            },
        )
        assert delivered.status_code == 200, delivered.text

        billing_after = (await c.get("/api/v1/billing/mcp-exports")).json()["data"]
        assert billing_after["summary"]["total_calls"] == 1
        assert billing_after["items"][0]["payment_status"] == "delivered"
        assert billing_after["items"][0]["delivered_at"] is not None
        assert billing_after["items"][0]["byte_size"] > 0


@pytest.mark.asyncio
async def test_qr_code_scan_to_pay_unique_amount_auto_detection_and_tx_replay_protection(
    tmp_path, monkeypatch
):
    payee = "0x5aea06EE6a753e3323Ec3D547f3cEe3A064FC641"
    mobile_payer = "0x91b2C3D4e5F60718293a4B5c6d7E8F9012345678"

    # 1) Verify QR SVG generator produces valid 33x33 Version 4-L QR matrix & data URL
    matrix = build_qr_matrix(payee)
    assert len(matrix) == 33 and all(len(row) == 33 for row in matrix)
    svg_url = generate_qr_svg_data_url(payee)
    assert svg_url.startswith("data:image/svg+xml;utf8,")
    assert "%3Csvg" in svg_url

    # 2) Configure live BSC payment mode with mock RPC transport
    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    monkeypatch.setenv("MEMO_VAULT_REQUIRE_PACK_PAYMENT", "1")
    monkeypatch.setenv("MEMO_VAULT_PAYMENT_SANDBOX", "0")
    monkeypatch.setenv("MEMO_VAULT_PAYEE_ADDRESS", payee)
    monkeypatch.setenv("MEMO_VAULT_BSC_RPC_URL", "http://mock-bsc-rpc.local")
    monkeypatch.setenv("MEMO_VAULT_MCP_PRICE_PER_1K_TOKENS", "0.002")
    monkeypatch.setenv("MEMO_VAULT_BILLING_CURRENCY", "USDC")

    chain_logs: list[dict] = []
    tx_receipts: dict[str, dict] = {}

    real_async_client = httpx.AsyncClient

    def _mock_rpc_handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        payload = _json.loads(request.content.decode("utf-8"))
        method = payload.get("method")
        if method == "eth_blockNumber":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(48_000_100)})
        if method == "eth_getLogs":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": list(chain_logs)})
        if method == "eth_call":
            params = payload.get("params") or [{}]
            to_addr = str(params[0].get("to", "")).lower()
            if to_addr == BSC_AGENT_ID_CONTRACT.lower():
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x" + "1".rjust(64, "0")})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x0"})
        if method == "eth_getTransactionReceipt":
            tx_h = (payload.get("params") or [""])[0]
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": tx_receipts.get(tx_h)})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": None})

    rpc_transport = httpx.MockTransport(_mock_rpc_handler)

    def _patched_async_client(*args, **kwargs):
        if "transport" not in kwargs:
            kwargs["transport"] = rpc_transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _patched_async_client)

    store = VaultStore(tmp_path)
    store.initialize()
    adapter = FakeAdapter()
    adapter.records["personal"] = [
        _seed_confirmed(
            store,
            memory_id="m_qr_1",
            everos_id="core_qr_1",
            project_id="personal",
            body="手机币安扫码转账自动查账核销测试记忆。",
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
    owner.include_router(exports.router, prefix="/api/v1")
    owner.include_router(grants.router, prefix="/api/v1")
    owner.include_router(billing.router, prefix="/api/v1")

    external = create_external_app(store=store, adapter=adapter)

    async with (
        real_async_client(
            transport=httpx.ASGITransport(app=owner), base_url="http://vault.test"
        ) as c,
        real_async_client(
            transport=httpx.ASGITransport(app=external), base_url="http://127.0.0.1"
        ) as ext,
    ):
        csrf = await _register_owner(c)
        assert (await c.post("/api/v1/gateway/resume", headers=csrf)).status_code == 200

        config = {
            "namespaces": ["personal"],
            "kinds": ["fact", "episode", "profile"],
            "format": "markdown",
            "evidence_mode": "none",
            "token_budget": 4000,
            "memory_ids": ["m_qr_1"],
        }
        preview = (await c.post("/api/v1/packs/preview", json=config, headers=csrf)).json()["data"]
        d1 = (
            await c.post(
                "/api/v1/grants/pack-drafts",
                json={
                    **config,
                    "preview_sha256": preview["preview_sha256"],
                    "preview_generated_at": preview["generated_at"],
                    "delivery_action": "copy",
                    "confirm_unrecoverable_transfer": True,
                },
                headers=csrf,
            )
        ).json()["data"]
        d2 = (
            await c.post(
                "/api/v1/grants/pack-drafts",
                json={
                    **config,
                    "preview_sha256": preview["preview_sha256"],
                    "preview_generated_at": preview["generated_at"],
                    "delivery_action": "copy",
                    "confirm_unrecoverable_transfer": True,
                },
                headers=csrf,
            )
        ).json()["data"]

        # Prepare QR order for draft 1 (idempotent when called twice)
        qr1 = (
            await c.post("/api/v1/billing/pay/prepare-qr", json={"draft_id": d1["draft_id"]}, headers=csrf)
        ).json()["data"]
        qr1_repeat = (
            await c.post("/api/v1/billing/pay/prepare-qr", json={"draft_id": d1["draft_id"]}, headers=csrf)
        ).json()["data"]
        assert qr1["order_id"] == qr1_repeat["order_id"]
        assert qr1["payee_address"] == payee
        assert qr1["sandbox_mode"] is False
        assert qr1["qr_svg_data_url"].startswith("data:image/svg+xml;utf8,")

        # Concurrent QR order for draft 2 allocates +0.000001 USDC anti-collision suffix
        qr2 = (
            await c.post("/api/v1/billing/pay/prepare-qr", json={"draft_id": d2["draft_id"]}, headers=csrf)
        ).json()["data"]
        assert qr2["order_id"] != qr1["order_id"]
        assert qr2["amount_usdc"] == round(qr1["amount_usdc"] + 0.000001, 6)

        # Polling before transfer returns pending
        chk_before = (
            await c.post("/api/v1/billing/pay/check-qr", json={"order_id": qr1["order_id"]}, headers=csrf)
        ).json()["data"]
        assert chk_before["status"] == "pending"

        # Simulate incoming mobile Binance App BSC USDC transfer matching qr1 exact amount
        tx_hash_1 = "0x" + "a1" * 32
        wei_1 = int(round(qr1["amount_usdc"] * 1_000_000)) * (10**12)
        payer_topic = "0x" + mobile_payer.lower().removeprefix("0x").rjust(64, "0")
        payee_topic = "0x" + payee.lower().removeprefix("0x").rjust(64, "0")
        chain_logs.append(
            {
                "address": BSC_USDC_CONTRACT,
                "transactionHash": tx_hash_1,
                "topics": [ERC20_TRANSFER_TOPIC, payer_topic, payee_topic],
                "data": hex(wei_1),
            }
        )

        # Auto-polling settles qr1 and leaves qr2 pending!
        chk_qr1 = (
            await c.post("/api/v1/billing/pay/check-qr", json={"order_id": qr1["draft_id"] and qr1["order_id"]}, headers=csrf)
        ).json()["data"]
        assert chk_qr1["status"] == "settled"
        assert chk_qr1["tx_hash"] == tx_hash_1
        assert chk_qr1["payer_wallet"].lower() == mobile_payer.lower()
        assert chk_qr1["agent_id_name"] == "Verified .ai Holder"

        chk_qr2 = (
            await c.post("/api/v1/billing/pay/check-qr", json={"order_id": qr2["order_id"]}, headers=csrf)
        ).json()["data"]
        assert chk_qr2["status"] == "pending"

        # Replay attack: trying to claim tx_hash_1 manually for qr2 is rejected with 409
        replay = await c.post(
            "/api/v1/billing/pay/check-qr",
            json={"order_id": qr2["order_id"], "tx_hash": tx_hash_1},
            headers=csrf,
        )
        assert replay.status_code == 409
        assert replay.json()["detail"]["code"] == "TX_ALREADY_CLAIMED"

        # Manual TxHash fallback verification settles qr2 when a valid receipt exists
        tx_hash_2 = "0x" + "b2" * 32
        wei_2 = int(round(qr2["amount_usdc"] * 1_000_000)) * (10**12)
        tx_receipts[tx_hash_2] = {
            "status": "0x1",
            "logs": [
                {
                    "address": BSC_USDC_CONTRACT,
                    "topics": [ERC20_TRANSFER_TOPIC, payer_topic, payee_topic],
                    "data": hex(wei_2),
                }
            ],
        }
        manual_ok = (
            await c.post(
                "/api/v1/billing/pay/check-qr",
                json={"order_id": qr2["order_id"], "tx_hash": tx_hash_2},
                headers=csrf,
            )
        ).json()["data"]
        assert manual_ok["status"] == "settled"
        assert manual_ok["tx_hash"] == tx_hash_2

        # Issue MCP grant using settled QR order 1 & deliver via MCP
        created = await c.post(
            "/api/v1/grants",
            json={
                "subject": "扫码支付测试助手",
                "purpose": "qr scan payment",
                "mode": "approved_pack",
                "project_ids": d1["project_ids"],
                "kinds": ["fact", "episode", "profile"],
                "operations": ["get_pack_info", "read_memory_pack"],
                "draft_id": d1["draft_id"],
                "payment_order_id": qr1["order_id"],
                "confirm_transfer": True,
            },
            headers=csrf,
        )
        assert created.status_code == 200, created.text
        grant = created.json()["data"]
        assert grant["payment"]["tx_hash"] == tx_hash_1

        delivered = await ext.post(
            f"/api/v1/external/packs/{grant['pack_id']}/deliver",
            headers={
                "Authorization": "Bearer " + grant["token"],
                "X-Vault-Client": "mcp",
            },
        )
        assert delivered.status_code == 200
        rows = (await c.get("/api/v1/billing/mcp-exports")).json()["data"]["items"]
        assert rows[0]["payment_status"] == "delivered"
        assert rows[0]["tx_hash"] == tx_hash_1
        assert rows[0]["payer_wallet"].lower() == mobile_payer.lower()


@pytest.mark.asyncio
async def test_mcp_x402_agent_wallet_flowchart_branches_and_idempotent_retry(
    tmp_path, monkeypatch
):
    import base64
    import json as _json

    from everos.entrypoints.memo_vault_mcp.server import GatewayMcpClient

    payee = "0x5aea06EE6a753e3323Ec3D547f3cEe3A064FC641"
    holder_wallet = "0x33A4b5C6d7E8f90123456789aBcDeF0123456789"
    no_agent_id_wallet = "0x44B5c6D7e8F9012345678901aBcDeF0123450000"

    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    monkeypatch.setenv("MEMO_VAULT_REQUIRE_PACK_PAYMENT", "0")
    monkeypatch.setenv("MEMO_VAULT_REQUIRE_MCP_DELIVERY_PAYMENT", "1")
    monkeypatch.setenv("MEMO_VAULT_REQUIRE_AGENT_ID", "1")
    monkeypatch.setenv("MEMO_VAULT_PAYMENT_SANDBOX", "0")
    monkeypatch.setenv("MEMO_VAULT_ENABLE_B402", "1")
    monkeypatch.setenv("MEMO_VAULT_PAYEE_ADDRESS", payee)
    monkeypatch.setenv("MEMO_VAULT_BINANCE_API_KEY", "BX-test-key")
    monkeypatch.setenv("MEMO_VAULT_BINANCE_SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("MEMO_VAULT_BINANCE_WEB3_URL", "http://mock-binance-web3.local")
    monkeypatch.setenv("MEMO_VAULT_BSC_RPC_URL", "http://mock-bsc-rpc.local")
    monkeypatch.setenv("MEMO_VAULT_MCP_PRICE_PER_1K_TOKENS", "0.002")
    monkeypatch.setenv("MEMO_VAULT_BILLING_CURRENCY", "USDC")

    counters = {"verify": 0, "settle": 0}
    tx_counter = {"seq": 0}

    real_async_client = httpx.AsyncClient

    def _mock_external_handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        body = _json.loads(request.content.decode("utf-8")) if request.content else {}
        if url_str.endswith("/build/papi/v2/b402/verify"):
            counters["verify"] += 1
            payer = (
                ((body.get("paymentPayload") or {}).get("payload") or {})
                .get("authorization", {})
                .get("from", "")
            )
            return httpx.Response(200, json={"isValid": True, "payer": payer})
        if url_str.endswith("/build/papi/v2/b402/settle"):
            counters["settle"] += 1
            tx_counter["seq"] += 1
            tx_h = "0x" + f"{tx_counter['seq']:064x}"
            return httpx.Response(200, json={"success": True, "transaction": tx_h})
        # BSC RPC eth_call for Agent ID balanceOf
        if body.get("method") == "eth_call":
            call_data = str(((body.get("params") or [{}])[0]).get("data", "")).lower()
            if holder_wallet.lower().removeprefix("0x") in call_data:
                return httpx.Response(
                    200, json={"jsonrpc": "2.0", "id": 1, "result": "0x" + "1".rjust(64, "0")}
                )
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x0"})
        return httpx.Response(404, json={"error": "not found"})

    mock_transport = httpx.MockTransport(_mock_external_handler)

    def _patched_async_client(*args, **kwargs):
        if "transport" not in kwargs:
            kwargs["transport"] = mock_transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _patched_async_client)

    store = VaultStore(tmp_path)
    store.initialize()
    adapter = FakeAdapter()
    adapter.records["personal"] = [
        _seed_confirmed(
            store,
            memory_id="m_x402_1",
            everos_id="core_x402_1",
            project_id="personal",
            body="Agentic Wallet x402 按 Token 计费与原订单幂等重试核心测试记忆。",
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
    owner.include_router(exports.router, prefix="/api/v1")
    owner.include_router(grants.router, prefix="/api/v1")
    owner.include_router(billing.router, prefix="/api/v1")

    external = create_external_app(store=store, adapter=adapter)

    async with (
        real_async_client(
            transport=httpx.ASGITransport(app=owner), base_url="http://vault.test"
        ) as c,
        real_async_client(
            transport=httpx.ASGITransport(app=external), base_url="http://127.0.0.1"
        ) as ext,
    ):
        csrf = await _register_owner(c)
        assert (await c.post("/api/v1/gateway/resume", headers=csrf)).status_code == 200

        # Step 0: Owner creates fixed Memory Pack grant WITHOUT any web payment!
        config = {
            "namespaces": ["personal"],
            "kinds": ["fact", "episode", "profile"],
            "format": "markdown",
            "evidence_mode": "none",
            "token_budget": 4000,
            "memory_ids": ["m_x402_1"],
        }
        preview = (await c.post("/api/v1/packs/preview", json=config, headers=csrf)).json()["data"]
        draft = (
            await c.post(
                "/api/v1/grants/pack-drafts",
                json={
                    **config,
                    "preview_sha256": preview["preview_sha256"],
                    "preview_generated_at": preview["generated_at"],
                    "delivery_action": "copy",
                    "confirm_unrecoverable_transfer": True,
                },
                headers=csrf,
            )
        ).json()["data"]
        assert draft["require_payment"] is False

        grant_resp = await c.post(
            "/api/v1/grants",
            json={
                "subject": "WorkBuddy Agent",
                "purpose": "x402 mcp payment test",
                "mode": "approved_pack",
                "project_ids": draft["project_ids"],
                "kinds": ["fact", "episode", "profile"],
                "operations": ["get_pack_info", "read_memory_pack"],
                "draft_id": draft["draft_id"],
                "confirm_transfer": True,
            },
            headers=csrf,
        )
        assert grant_resp.status_code == 200, grant_resp.text
        grant = grant_resp.json()["data"]
        mcp_client = GatewayMcpClient("http://127.0.0.1", grant["token"], http=ext)

        # Decision 1 (Negative): Invalid permission -> Deny immediately WITHOUT returning 402!
        assert (await c.post("/api/v1/gateway/pause", headers=csrf)).status_code == 200
        paused_res = await mcp_client.request(f"/packs/{grant['pack_id']}/deliver", {})
        assert paused_res["error"] == "ACCESS_DENIED"
        assert paused_res["status"] == 403
        assert (await c.post("/api/v1/gateway/resume", headers=csrf)).status_code == 200

        # Decision 1 (Positive): Valid permission -> Vault returns HTTP 402 x402 payment requirements!
        quote_res = await mcp_client.request(f"/packs/{grant['pack_id']}/deliver", {})
        assert quote_res["error"] == "PAYMENT_REQUIRED"
        assert quote_res["status"] == 402
        assert quote_res["payment_required_header"]
        assert quote_res["amount_usdc"] >= 0.001
        order_id = quote_res["order_id"]
        assert quote_res["payment_requirements"]["x402Version"] == 2

        # Decision 4 (Negative): Wallet without .ai Agent ID is rejected BEFORE /b402/settle is called!
        no_id_sig = base64.b64encode(
            _json.dumps(
                {
                    "x402Version": 2,
                    "payload": {
                        "signature": "0x" + "11" * 65,
                        "authorization": {"from": no_agent_id_wallet},
                    },
                }
            ).encode("utf-8")
        ).decode("ascii")
        denied_no_id = await mcp_client.request(
            f"/packs/{grant['pack_id']}/deliver",
            {"order_id": order_id, "payment_signature": no_id_sig},
        )
        assert denied_no_id["error"] == "AGENT_ID_REQUIRED"
        assert denied_no_id["status"] == 403
        assert counters["verify"] == 1
        assert counters["settle"] == 0  # Zero funds deducted!

        # Decision 4 (Positive) + Decision 5 (Transient Failure -> Idempotent Retry without double charge!)
        valid_sig = base64.b64encode(
            _json.dumps(
                {
                    "x402Version": 2,
                    "payload": {
                        "signature": "0x" + "22" * 65,
                        "authorization": {"from": holder_wallet},
                    },
                }
            ).encode("utf-8")
        ).decode("ascii")

        ext_gw_service = external.state.gateway_service
        orig_load_sources = ext_gw_service.load_sources
        load_calls = {"n": 0}

        async def _flaky_load_sources(scope):
            load_calls["n"] += 1
            # 1st call is precheck_paid_operation (succeeds); 2nd call is post-settle execution (fails transiently!)
            if load_calls["n"] == 2:
                raise RuntimeError("transient upstream storage blip")
            return await orig_load_sources(scope)

        ext_gw_service.load_sources = _flaky_load_sources
        retryable = await mcp_client.request(
            f"/packs/{grant['pack_id']}/deliver",
            {"order_id": order_id, "payment_signature": valid_sig},
        )
        assert retryable["error"] == "DELIVERY_RETRYABLE"
        assert retryable["status"] == 503
        assert retryable["payment_status"] == "settled"
        assert counters["settle"] == 1

        # Restore storage and retry WITHOUT paying again -> settles_count MUST stay 1 and memory pack is delivered!
        ext_gw_service.load_sources = orig_load_sources
        delivered = await mcp_client.request(
            f"/packs/{grant['pack_id']}/deliver",
            {"order_id": order_id},
        )
        assert "error" not in delivered, delivered
        assert counters["settle"] == 1  # Strictly no second charge!
        assert "幂等重试核心测试记忆" in delivered["data"]["rendered_content"]
        assert (
            delivered["data"]["payment_settlement"]["payer_wallet"].lower()
            == holder_wallet.lower()
        )
        assert (
            delivered["data"]["payment_settlement"]["agent_id"]
            == "Verified .ai Holder"
        )

        # Verify dual recording: Billing Page + Grant Audit Log!
        billing_rows = (await c.get("/api/v1/billing/mcp-exports")).json()["data"]["items"]
        assert len(billing_rows) == 1
        assert billing_rows[0]["payment_status"] == "delivered"
        assert billing_rows[0]["payer_wallet"].lower() == holder_wallet.lower()
        assert billing_rows[0]["agent_id_name"] == "Verified .ai Holder"
        assert billing_rows[0]["tx_hash"].startswith("0x")

        audit_rows = (
            await c.get(f"/api/v1/grants/{grant['id']}/audit")
        ).json()["data"]
        admitted_audit = next(
            r for r in audit_rows if r["operation"] == "read_memory_pack" and r["outcome"] == "admitted"
        )
        audit_meta = _json.loads(admitted_audit["metadata_json"])
        assert audit_meta["payment"]["order_id"] == order_id
        assert audit_meta["payment"]["payer_wallet"].lower() == holder_wallet.lower()
        assert audit_meta["payment"]["agent_id"] == "Verified .ai Holder"


@pytest.mark.asyncio
async def test_per_call_pricing_usage_orders_identities_and_x402_simulation(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    monkeypatch.setenv("MEMO_VAULT_PRICING_MODE", "per_call")
    monkeypatch.setenv("MEMO_VAULT_MCP_PRICE_PER_CALL", "0.001")
    monkeypatch.setenv("MEMO_VAULT_BILLING_CURRENCY", "USDT")
    monkeypatch.setenv("MEMO_VAULT_PAYMENT_SANDBOX", "1")

    store = VaultStore(tmp_path)
    store.initialize()
    adapter = FakeAdapter()
    adapter.records["personal"] = [
        _seed_confirmed(
            store,
            memory_id="m_sim_1",
            everos_id="core_sim_1",
            project_id="personal",
            body="按次计费 0.001 USDT 与 x402 模拟调用记忆上下文构建测试。",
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
    owner.include_router(exports.router, prefix="/api/v1")
    owner.include_router(grants.router, prefix="/api/v1")
    owner.include_router(billing.router, prefix="/api/v1")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=owner), base_url="http://vault.test"
    ) as c:
        csrf = await _register_owner(c)
        assert (await c.post("/api/v1/gateway/resume", headers=csrf)).status_code == 200

        # Create a live_scope grant with build_context
        g_res = await c.post(
            "/api/v1/grants",
            json={
                "subject": "agent:dev-assistant",
                "purpose": "context build test",
                "mode": "live_scope",
                "project_ids": ["personal"],
                "kinds": ["fact", "episode", "profile"],
                "operations": ["search_memory", "build_context"],
                "confirm_transfer": True,
                "confirm_future_allow": True,
            },
            headers=csrf,
        )
        assert g_res.status_code == 200, g_res.text
        grant = g_res.json()["data"]

        # 1) Initial usage-orders shows per_call 0.001 USDT & unverified subject identity
        init_usage = (await c.get("/api/v1/billing/usage-orders")).json()["data"]
        assert init_usage["pricing"]["pricing_mode"] == "per_call"
        assert init_usage["pricing"]["price_per_call"] == 0.001
        assert init_usage["pricing"]["currency"] == "USDT"
        assert init_usage["identities"] == [
            {
                "subject": "agent:dev-assistant",
                "agent_id_name": "",
                "payer_wallet": "",
                "is_sandbox": False,
                "verified": False,
                "last_verified_at": None,
            }
        ]

        # 2) Simulate x402 quote -> VP-0001 pending ('待支付')
        q1 = (
            await c.post(
                "/api/v1/billing/x402-sim/quote",
                json={"grant_id": grant["id"], "operation": "build_context"},
                headers=csrf,
            )
        ).json()["data"]
        assert q1["order_id"] == "VP-0001"
        assert q1["amount"] == 0.001
        assert q1["currency"] == "USDT"
        assert q1["status_label"] == "待支付"

        # 3) Execute 'service_retry' -> status 'settled' ('待重试'), then 'retry_deliver' -> 'delivered' ('已完成')
        r_retry = (
            await c.post(
                "/api/v1/billing/x402-sim/execute",
                json={"order_id": "VP-0001", "scenario": "service_retry"},
                headers=csrf,
            )
        ).json()["data"]
        assert r_retry["order"]["status"] == "settled"
        assert r_retry["order"]["net_amount"] == 0
        assert r_retry["order"]["status_label"] == "待重试"

        r_ok = (
            await c.post(
                "/api/v1/billing/x402-sim/execute",
                json={"order_id": "VP-0001", "scenario": "retry_deliver"},
                headers=csrf,
            )
        ).json()["data"]
        assert r_ok["order"]["status"] == "delivered"
        assert r_ok["order"]["net_amount"] == 0
        assert r_ok["order"]["status_label"] == "已完成"
        assert r_ok["delivered_preview"]["delivered_count"] == 1

        # 4) Verify failed scenario -> VP-0002 ('支付失败', net_amount == 0)
        q2 = (
            await c.post(
                "/api/v1/billing/x402-sim/quote",
                json={"grant_id": grant["id"], "operation": "build_context"},
                headers=csrf,
            )
        ).json()["data"]
        assert q2["order_id"] == "VP-0002"
        r_fail = (
            await c.post(
                "/api/v1/billing/x402-sim/execute",
                json={"order_id": "VP-0002", "scenario": "identity_failed"},
                headers=csrf,
            )
        ).json()["data"]
        assert r_fail["order"]["status"] == "failed"
        assert r_fail["order"]["status_label"] == "支付失败"
        assert r_fail["order"]["net_amount"] == 0.0

        # 5) Check aggregated stats, verified identity, and streamlined status filter
        after_usage = (await c.get("/api/v1/billing/usage-orders")).json()["data"]
        assert after_usage["stats"] == {
            "total_orders": 2,
            "delivered_orders": 1,
            "paid_orders": 0,
            "total_revenue": 0.0,
            "revenue_by_currency": {},
            "verified_wallets": 1,
            "currency": "USDT",
        }
        assert after_usage["identities"][0]["verified"] is True
        assert after_usage["identities"][0]["agent_id_name"] == "dev-assistant.ai"
        assert after_usage["identities"][0]["payer_wallet"].startswith("0x")

        only_done = (
            await c.get("/api/v1/billing/usage-orders?status=delivered")
        ).json()["data"]
        assert len(only_done["orders"]) == 1
        assert only_done["orders"][0]["order_id"] == "VP-0001"


def test_usage_orders_keep_simulations_out_of_real_payment_totals(tmp_path):
    repo = GatewayRepository(tmp_path / "gateway.sqlite")
    repo.initialize()
    with repo.connect() as db:
        db.executemany(
            """INSERT INTO pack_payment_orders
               (id, draft_id, payer_wallet, amount_usdc, currency, is_sandbox,
                status, tx_hash, created_at)
               VALUES (?, '', '', 0.001, 'USDT', ?, 'delivered', ?, ?)""",
            [
                ("VP-0009", 1, "0x" + "09" * 32, "2026-12-15T10:00:00Z"),
                ("VP-0010", 1, "0x" + "10" * 32, "2026-12-15T10:01:00Z"),
                ("VP-0012", 0, "0x" + "12" * 32, "2026-12-15T10:02:00Z"),
            ],
        )

    result = repo.list_usage_orders_and_identities(status_filter="delivered")
    assert result["stats"]["delivered_orders"] == 3
    assert result["stats"]["paid_orders"] == 1
    assert result["stats"]["total_revenue"] == 0.001
    assert result["stats"]["revenue_by_currency"] == {"USDT": 0.001}
    assert [row["net_amount"] for row in result["orders"]] == [0.001, 0, 0]
    assert all(row["amount"] == 0.001 for row in result["orders"])
    assert [(row["order_id"], row["is_sandbox"]) for row in result["orders"]] == [
        ("VP-0012", False),
        ("VP-0010", True),
        ("VP-0009", True),
    ]

    with repo.connect() as db:
        db.execute(
            """INSERT INTO pack_payment_orders
               (id, draft_id, payer_wallet, amount_usdc, currency, is_sandbox,
                status, tx_hash, created_at)
               VALUES ('VP-0013', '', '', 0.002, 'USDC', 0, 'settled', ?, ?)""",
            ("0x" + "13" * 32, "2026-12-15T10:03:00Z"),
        )
    stats = repo.list_usage_orders_and_identities(page_size=1)["stats"]
    assert stats["paid_orders"] == 2
    assert stats["total_revenue"] == 0.001
    assert stats["revenue_by_currency"] == {"USDT": 0.001, "USDC": 0.002}


@pytest.mark.parametrize("receipt_currency", ["USDT", "USDC"])
async def test_mcp_direct_payment_must_match_order_currency(
    monkeypatch, receipt_currency
):
    from everos.entrypoints.memo_vault.binance_web3_client import (
        BSC_USDT_CONTRACT,
        BinanceWeb3PaymentClient,
        PaymentGatewayError,
    )

    payer = "0x" + "11" * 20
    payee = "0x" + "22" * 20
    tx_hash = "0x" + "ab" * 32
    monkeypatch.setenv("MEMO_VAULT_PAYEE_ADDRESS", payee)
    monkeypatch.setenv("MEMO_VAULT_PAYMENT_SANDBOX", "0")
    monkeypatch.setenv("MEMO_VAULT_ENABLE_B402", "0")
    monkeypatch.setenv("MEMO_VAULT_REQUIRE_AGENT_ID", "1")
    client = BinanceWeb3PaymentClient()

    def handle_rpc(request):
        import json

        if json.loads(request.content)["method"] == "eth_call":
            return httpx.Response(200, json={"result": "0x1"})
        return httpx.Response(
            200,
            json={
                "result": {
                    "status": "0x1",
                    "logs": [
                        {
                            "address": BSC_USDT_CONTRACT
                            if receipt_currency == "USDT"
                            else BSC_USDC_CONTRACT,
                            "topics": [
                                ERC20_TRANSFER_TOPIC,
                                "0x" + payer[2:].zfill(64),
                                "0x" + payee[2:].zfill(64),
                            ],
                            "data": hex(10**14),
                        }
                    ],
                }
            },
        )

    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: async_client(
            transport=httpx.MockTransport(handle_rpc), **kwargs
        ),
    )
    order = {"id": "test-order", "amount_usdc": 0.0001, "currency": "USDT"}
    if receipt_currency == "USDT":
        result = await client.verify_and_settle_mcp_payment(
            order=order, tx_hash=tx_hash
        )
        assert result["settled"] and result["payer_wallet"] == payer
    else:
        with pytest.raises(PaymentGatewayError) as error:
            await client.verify_and_settle_mcp_payment(order=order, tx_hash=tx_hash)
        assert error.value.code == "TRANSFER_LOG_MISMATCH"
        assert "USDT" in str(error.value)
