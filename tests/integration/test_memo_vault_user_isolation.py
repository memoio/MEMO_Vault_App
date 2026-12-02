"""Tenant boundaries through normal HTTP routes and delegated gateway tokens."""

import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI, Request

from everos.entrypoints.memo_vault.agent_chat_service import AgentChatStore
from everos.entrypoints.memo_vault.auth import OwnerSecurity, install_owner_security
from everos.entrypoints.memo_vault.external_app import create_external_app
from everos.entrypoints.memo_vault.gateway_runtime import configure_gateway
from everos.entrypoints.memo_vault.routes import (
    agent_chat,
    billing,
    candidates,
    data_vault_export,
    exports,
    grants,
    imports,
    memories,
    plugin_ingest,
    projects,
)
from everos.entrypoints.memo_vault.storage import VaultStore
from everos.entrypoints.memo_vault.tenancy import manager
from tests.unit.entrypoints.memo_vault.test_plugin_ingest import _web_payload
from tests.unit.test_entrypoints.test_api.test_routes.test_memo_vault_exports import (
    FakeAdapter,
    _seed_confirmed,
)
from tests.unit.test_entrypoints.test_memo_vault_billing import _create_and_deliver_pack


class ScopedAdapter(FakeAdapter):
    async def list_user_memories(self, **scope):
        return self.records.get(
            (scope["app_id"], scope["user_id"], scope["project_id"]), []
        )

    async def get_user_memory(self, **scope):
        for record in await self.list_user_memories(**scope):
            if record.memory_id == scope["memory_id"]:
                return record
        return None


def make_app(path, adapter):
    store = VaultStore(path)
    store.initialize()
    app = FastAPI()
    app.state.vault_store = store
    app.state.everos_adapter = adapter
    app.state.agent_chat_store = AgentChatStore(store)
    app.state.agent_chat_store.initialize()
    configure_gateway(app, store, adapter)
    app.state.owner_security = OwnerSecurity(
        path, store=store, allowed_origins=["http://vault.test"]
    )
    install_owner_security(app)
    for route in (
        projects,
        imports,
        candidates,
        memories,
        exports,
        grants,
        billing,
        plugin_ingest,
        data_vault_export,
        agent_chat,
    ):
        app.include_router(route.router, prefix="/api/v1")
    app.include_router(agent_chat.plugin_router, prefix="/api/v1")

    @app.get("/api/v1/tenant-probe")
    async def probe(request: Request):
        before = request.app.state.vault_store.get_identity()["user_id"]
        await asyncio.sleep(0.02)
        after = request.app.state.vault_store.get_identity()["user_id"]
        return {"before": before, "after": after}

    return app


async def register(client, email):
    response = await client.post(
        "/api/v1/auth/register", json={"email": email, "password": "Password123"}
    )
    assert response.status_code == 201, response.text
    return response.json()["user"]["id"], {
        "X-Vault-CSRF": response.json()["csrf_token"]
    }


@pytest.mark.asyncio
async def test_account_stores_concurrent_projects_files_chat_and_plugin_tokens(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    app = make_app(tmp_path, ScopedAdapter())
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://vault.test"
        ) as alice,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://vault.test"
        ) as bob,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://vault.test"
        ) as plugin,
    ):
        aid, ah = await register(alice, "alice@example.com")
        bid, bh = await register(bob, "bob@example.com")

        async def create(client, headers, name):
            response = await client.post(
                "/api/v1/projects",
                json={"name": name, "parent_project_id": None},
                headers=headers,
            )
            assert response.status_code == 201, response.text
            return response.json()["data"]["project_id"]

        ap, bp = await asyncio.gather(
            create(alice, ah, "Alice Only"), create(bob, bh, "Bob Only")
        )
        for client, own, other in ((alice, ap, bp), (bob, bp, ap)):
            data = (await client.get("/api/v1/projects")).json()["data"]["projects"]
            ids = {p["project_id"] for p in data}
            assert own in ids and other not in ids
        # Supplying another tenant's project ID never creates a child there.
        denied = await bob.post(
            "/api/v1/projects",
            json={"name": "attack", "parent_project_id": ap},
            headers=bh,
        )
        assert denied.status_code == 404

        alice_store = manager(app).for_user(aid).state.vault_store
        bob_store = manager(app).for_user(bid).state.vault_store
        assert alice_store.database_path != bob_store.database_path
        assert (
            alice_store.get_identity()["user_id"] != bob_store.get_identity()["user_id"]
        )

        # Anonymous browser extensions no longer bypass owner auth.
        anonymous = await plugin.get(
            "/api/v1/plugin/projects", headers={"Origin": "chrome-extension://abcdef"}
        )
        assert anonymous.status_code in (401, 403)
        issued = await bob.post("/api/v1/auth/plugin-token", headers=bh)
        assert issued.status_code == 200, issued.text
        token = issued.json()["token"]
        ph = {"Origin": "chrome-extension://abcdef", "Authorization": "Bearer " + token}
        listed = await plugin.get("/api/v1/plugin/projects", headers=ph)
        assert listed.status_code == 200, listed.text
        ids = {p["project_id"] for p in listed.json()["data"]["projects"]}
        assert bp in ids and ap not in ids
        stored = await plugin.post(
            "/api/v1/plugin/data-vault/records",
            json={
                "project_id": "personal",
                "payload": _web_payload(title="Bob Secret"),
            },
            headers=ph,
        )
        assert stored.status_code == 201, stored.text
        rid = stored.json()["data"]["record_id"]
        assert (
            "Bob Secret"
            in (await bob.get(f"/api/v1/data-vault/records/{rid}/html")).text
        )
        assert (
            await alice.get(f"/api/v1/data-vault/records/{rid}/html")
        ).status_code == 404
        assert (
            await alice.post(
                "/api/v1/data-vault/records/export-zip",
                json={"record_ids": [rid]},
                headers=ah,
            )
        ).status_code == 404
        assert (
            await alice.delete(f"/api/v1/data-vault/records/{rid}", headers=ah)
        ).status_code == 404
        # Chat IDs and background task state remain tenant-owned.
        chat = await bob.post(
            "/api/v1/agent-chat/sessions", json={"project_id": "personal"}, headers=bh
        )
        assert chat.status_code == 201, chat.text
        sid = chat.json()["data"]["id"]
        assert (
            await alice.get(f"/api/v1/agent-chat/sessions/{sid}")
        ).status_code == 404
        assert (
            await alice.delete(f"/api/v1/agent-chat/sessions/{sid}", headers=ah)
        ).status_code == 404

        revoked = await bob.delete("/api/v1/auth/plugin-token", headers=bh)
        assert revoked.status_code == 200
        assert (
            await plugin.get("/api/v1/plugin/projects", headers=ph)
        ).status_code in (401, 403)
        # Enabling demo config cannot expose real accounts anonymously.
        app.state.owner_security.public_demo = True
        assert (await plugin.get("/api/v1/projects")).status_code == 401
        assert (await bob.get("/api/v1/projects")).status_code == 200
        app.state.owner_security.public_demo = False
        # Persisted mapping survives creating a new owner app.
        restarted = make_app(tmp_path, ScopedAdapter())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=restarted), base_url="http://vault.test"
        ) as resumed:
            login = await resumed.post(
                "/api/v1/auth/login",
                json={"email": "bob@example.com", "password": "Password123"},
            )
            assert login.status_code == 200
            listed = (await resumed.get("/api/v1/projects")).json()["data"]["projects"]
            assert bp in {p["project_id"] for p in listed}
            assert ap not in {p["project_id"] for p in listed}
        await manager(restarted).close()
    await manager(app).close()


@pytest.mark.asyncio
async def test_memory_grants_billing_and_gateway_token_routing(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    monkeypatch.setenv("MEMO_VAULT_REQUIRE_PACK_PAYMENT", "0")
    monkeypatch.setenv("MEMO_VAULT_REQUIRE_MCP_DELIVERY_PAYMENT", "0")
    adapter = ScopedAdapter()
    app = make_app(tmp_path, adapter)
    external = create_external_app(store=app.state.vault_store, adapter=adapter)
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://vault.test"
        ) as alice,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://vault.test"
        ) as bob,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=external), base_url="http://127.0.0.1"
        ) as ext,
    ):
        aid, ah = await register(alice, "alice@example.com")
        bid, bh = await register(bob, "bob@example.com")
        grants_by_user = []
        for uid, client, headers, label in (
            (aid, alice, ah, "Alice private"),
            (bid, bob, bh, "Bob private"),
        ):
            tenant = manager(app).for_user(uid)
            store = tenant.state.vault_store
            record = _seed_confirmed(
                store, memory_id="same-memory", everos_id="same-core", body=label
            )
            identity = store.get_identity()
            adapter.records[(identity["app_id"], identity["user_id"], "personal")] = [
                record
            ]
            assert (
                await client.post("/api/v1/gateway/resume", headers=headers)
            ).status_code == 200
            grant = await _create_and_deliver_pack(
                client,
                ext,
                headers,
                subject=label,
                project_id="personal",
                memory_id="same-memory",
            )
            grants_by_user.append(grant)
            own = await client.get("/api/v1/memories/same-memory?project_id=personal")
            assert own.status_code == 200, own.text
            assert label in own.text
        ag, bg = grants_by_user
        for client, own, other in ((alice, ag, bg), (bob, bg, ag)):
            rows = (await client.get("/api/v1/grants")).json()["data"]["items"]
            assert own["id"] in {r["id"] for r in rows}
            assert other["id"] not in {r["id"] for r in rows}
            rows = (await client.get("/api/v1/billing/mcp-exports")).json()["data"][
                "items"
            ]
            assert len(rows) == 1
            assert rows[0]["grant_id"] == own["id"]
        # A user's capability resolves to its space on the separate listener.
        for own, other, text, hidden in (
            (ag, bg, "Alice private", "Bob private"),
            (bg, ag, "Bob private", "Alice private"),
        ):
            headers = {"Authorization": "Bearer " + own["token"]}
            delivered = await ext.post(
                f"/api/v1/external/packs/{own['pack_id']}/deliver", headers=headers
            )
            assert delivered.status_code == 200, delivered.text
            content = json.dumps(delivered.json(), ensure_ascii=False)
            assert text in content and hidden not in content
            denied = await ext.post(
                f"/api/v1/external/packs/{other['pack_id']}/deliver", headers=headers
            )
            assert denied.status_code == 403, denied.text
        # A changed cookie must not silently switch the UI to another account.
        mismatch = await bob.get("/api/v1/projects", headers={"X-Vault-User": aid})
        assert mismatch.status_code == 401
    await manager(app).close()
    await manager(external).close()
