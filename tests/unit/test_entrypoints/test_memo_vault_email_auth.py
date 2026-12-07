"""Unit tests for MEMO Vault email-only registration, login, logout, and sessions."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from everos.entrypoints.memo_vault.auth import OwnerSecurity, install_owner_security
from everos.entrypoints.memo_vault.storage import VaultStore


def _build_auth_app(tmp_path) -> FastAPI:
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


@pytest.mark.asyncio
async def test_email_register_login_logout_and_persistence(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    app = _build_auth_app(tmp_path)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://vault.test"
    ) as client:
        # Unauthenticated requests are rejected
        assert (await client.get("/api/v1/protected")).status_code == 401
        session0 = (await client.get("/api/v1/auth/session")).json()
        assert session0 == {
            "authenticated": False,
            "csrf_token": None,
            "user": None,
            "memo_agent_claim": None,
        }

        # Legacy token login endpoint is removed and Bearer secret is rejected
        secret = app.state.owner_security.secret
        assert (
            await client.post(
                "/api/v1/auth/session",
                json={"token": secret},
                headers={"Origin": "http://vault.test"},
            )
        ).status_code == 405
        assert (
            await client.get(
                "/api/v1/protected",
                headers={"Authorization": f"Bearer {secret}"},
            )
        ).status_code == 401

        # Invalid email / short password rejected
        assert (
            await client.post(
                "/api/v1/auth/register",
                json={"email": "not-an-email", "password": "Password123"},
                headers={"Origin": "http://vault.test"},
            )
        ).status_code == 422
        assert (
            await client.post(
                "/api/v1/auth/register",
                json={"email": "alice@example.com", "password": "short"},
                headers={"Origin": "http://vault.test"},
            )
        ).status_code == 422

        # Cross-origin register rejected
        assert (
            await client.post(
                "/api/v1/auth/register",
                json={"email": "alice@example.com", "password": "Password123"},
                headers={"Origin": "http://evil.test"},
            )
        ).status_code == 403

        # Register succeeds and sets session cookie
        reg = await client.post(
            "/api/v1/auth/register",
            json={"email": "  Alice@Example.com ", "password": "Password123"},
            headers={"Origin": "http://vault.test"},
        )
        assert reg.status_code == 201
        body = reg.json()
        assert body["authenticated"] is True
        assert body["user"]["email"] == "alice@example.com"
        assert body["user"]["display_name"] == "alice"
        csrf = body["csrf_token"]

        # Duplicate email (case-insensitive) returns 409
        dup = await client.post(
            "/api/v1/auth/register",
            json={"email": "alice@example.com", "password": "AnotherPassword123"},
            headers={"Origin": "http://vault.test"},
        )
        assert dup.status_code == 409
        assert dup.json()["detail"]["code"] == "EMAIL_ALREADY_REGISTERED"

        # Protected read & CSRF-guarded write work
        assert (await client.get("/api/v1/protected")).status_code == 200
        assert (await client.post("/api/v1/protected")).status_code == 403
        assert (
            await client.post("/api/v1/protected", headers={"X-Vault-CSRF": csrf})
        ).status_code == 200

        # Session survives recreating OwnerSecurity (service restart)
        app.state.owner_security = OwnerSecurity(
            tmp_path,
            store=app.state.vault_store,
            allowed_origins=["http://vault.test"],
        )
        resumed = (await client.get("/api/v1/auth/session")).json()
        assert resumed["authenticated"] is True
        assert resumed["user"]["email"] == "alice@example.com"

        # Logout requires CSRF when logged in, then invalidates session
        assert (
            await client.post(
                "/api/v1/auth/logout", headers={"Origin": "http://vault.test"}
            )
        ).status_code == 403
        out = await client.post(
            "/api/v1/auth/logout",
            headers={"Origin": "http://vault.test", "X-Vault-CSRF": csrf},
        )
        assert out.status_code == 200
        assert out.json()["authenticated"] is False
        assert (await client.get("/api/v1/protected")).status_code == 401

        # Wrong password rejected
        bad = await client.post(
            "/api/v1/auth/login",
            json={"email": "alice@example.com", "password": "WrongPassword999"},
            headers={"Origin": "http://vault.test"},
        )
        assert bad.status_code == 401
        assert bad.json()["detail"]["code"] == "INVALID_CREDENTIALS"

        # Correct password succeeds
        ok = await client.post(
            "/api/v1/auth/login",
            json={"email": "ALICE@EXAMPLE.COM", "password": "Password123"},
            headers={"Origin": "http://vault.test"},
        )
        assert ok.status_code == 200
        assert ok.json()["user"]["email"] == "alice@example.com"
        assert (await client.get("/api/v1/protected")).status_code == 200


@pytest.mark.asyncio
async def test_agent_id_lookup_does_not_grant_a_session(tmp_path, monkeypatch):
    from everos.entrypoints.memo_vault import auth

    app = _build_auth_app(tmp_path)
    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    called = []

    async def lookup(name):
        called.append(name)
        if name == "unavailable.ai":
            raise ValueError("unavailable")
        return name == "amber123.ai"

    monkeypatch.setattr(auth, "lookup_agent_id", lookup, raising=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://vault.test",
        headers={"Origin": "http://vault.test"},
    ) as client:
        path = "/api/v1/auth/agent-id/lookup"
        valid = await client.post(path, json={"name": "AMBER123"})
        assert valid.status_code == 200
        assert valid.json() == {"name": "amber123.ai", "exists": True}
        assert "set-cookie" not in valid.headers
        assert (await client.get("/api/v1/protected")).status_code == 401
        missing = await client.post(path, json={"name": "missing.ai"})
        assert missing.json() == {"name": "missing.ai", "exists": False}
        assert (await client.post(path, json={"name": "bad!"})).status_code == 422
        assert (await client.post(path, json={"name": "unavailable"})).status_code == 503
    assert called == ["amber123.ai", "missing.ai", "unavailable.ai"]


@pytest.mark.asyncio
async def test_agent_id_registration_persists_only_a_pending_application(tmp_path, monkeypatch):
    from everos.entrypoints.memo_vault import auth

    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    app = _build_auth_app(tmp_path)

    async def lookup(name):
        if name == "unavailable.ai":
            raise ValueError("upstream unavailable")
        return name == "amber123.ai"

    monkeypatch.setattr(auth, "lookup_agent_id", lookup)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://vault.test",
        headers={"Origin": "http://vault.test"},
    ) as client:
        path = "/api/v1/auth/agent-id/register"
        payload = {"name": " Amber123.AI ", "password": "Password123"}
        response = await client.post(path, json=payload)
        assert response.status_code == 201
        data = response.json()
        assert data["name"] == "amber123.ai"
        assert data["status"] == "pending_payment"
        assert "set-cookie" not in response.headers
        assert (await client.get("/api/v1/protected")).status_code == 401

        second = await client.post(path, json=payload)
        assert second.status_code == 201
        assert second.json()["registration_id"] != data["registration_id"]
        assert (await client.post(path, json=payload | {"name": "missing"})).status_code == 422
        assert (await client.post(path, json=payload | {"name": "unavailable"})).status_code == 503
        assert (await client.post(path, json=payload | {"password": "short"})).status_code == 422
        assert (await client.post(path, json=payload, headers={"Origin": "http://evil.test"})).status_code == 403

    with app.state.vault_store.connect() as db:
        rows = db.execute("SELECT * FROM vault_agent_id_registrations").fetchall()
    assert len(rows) == 2
    assert all(row["status"] == "pending_payment" for row in rows)
    assert all(row["agent_id"] == "amber123.ai" for row in rows)
    assert all(auth.verify_password(payload["password"], row["password_hash"]) for row in rows)
    assert all(payload["password"] not in row["password_hash"] for row in rows)


@pytest.mark.asyncio
async def test_agent_id_lookup_uses_configured_proxy_and_rpc_fallback(monkeypatch):
    from everos.entrypoints.memo_vault.binance_web3_client import BinanceWeb3PaymentClient

    monkeypatch.setenv("MEMO_VAULT_LOOKUP_PROXY", "http://proxy.test:8080")
    monkeypatch.setenv("MEMO_VAULT_BSC_RPC_URL", "https://failed-rpc.test")
    used_proxies = []
    real_client = httpx.AsyncClient

    def handler(request):
        if request.url.host == "nameapi.space.id":
            return httpx.Response(200, json={"address": "0x" + "11" * 20})
        if request.url.host == "failed-rpc.test":
            raise httpx.ConnectTimeout("unreachable", request=request)
        return httpx.Response(200, json={"result": "0x" + "0" * 63 + "1"})

    def factory(**kwargs):
        used_proxies.append(kwargs.pop("proxy", None))
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    assert await BinanceWeb3PaymentClient().lookup_agent_id("amber123.ai")
    assert used_proxies == ["http://proxy.test:8080"]


@pytest.mark.asyncio
async def test_agent_id_check_quick_register_and_login(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    app = _build_auth_app(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://vault.test",
        headers={"Origin": "http://vault.test"},
    ) as client:
        # 1. Not in DB yet (default .ai suffix)
        check_missing = await client.post("/api/v1/auth/agent-id/check", json={"name": "amber123"})
        assert check_missing.status_code == 200
        assert check_missing.json() == {"name": "amber123.ai", "registered": False}

        # 2. Quick register with a single password -> immediately logs in
        reg = await client.post(
            "/api/v1/auth/agent-id/quick-register",
            json={"name": "amber123", "password": "Password123"},
        )
        assert reg.status_code == 201
        assert reg.json()["user"]["email"] == "amber123.ai"
        assert "set-cookie" in reg.headers
        assert (await client.get("/api/v1/protected")).status_code == 200

        # 3. Duplicate quick-register returns 409
        dup = await client.post(
            "/api/v1/auth/agent-id/quick-register",
            json={"name": "amber123.ai", "password": "Password123"},
        )
        assert dup.status_code == 409

        # 4. Now check reports registered=True
        check_found = await client.post("/api/v1/auth/agent-id/check", json={"name": "amber123.ai"})
        assert check_found.status_code == 200
        assert check_found.json() == {"name": "amber123.ai", "registered": True}

        # 5. Direct login with Agent ID + password succeeds
        login = await client.post(
            "/api/v1/auth/login",
            json={"email": "amber123.ai", "password": "Password123"},
        )
        assert login.status_code == 200
        assert login.json()["user"]["email"] == "amber123.ai"
