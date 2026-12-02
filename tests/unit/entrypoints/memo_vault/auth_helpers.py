"""Authenticate plugin tests through the same owner endpoints as the UI."""


def connect_plugin(client):
    registration = client.post(
        "/api/v1/auth/register",
        json={"email": "plugin-owner@example.com", "password": "Password123"},
    )
    if registration.status_code == 409:
        registration = client.post(
            "/api/v1/auth/login",
            json={"email": "plugin-owner@example.com", "password": "Password123"},
        )
    assert registration.status_code in (200, 201), registration.text
    csrf = registration.json()["csrf_token"]
    client.headers["X-Vault-CSRF"] = csrf
    issued = client.post("/api/v1/auth/plugin-token")
    assert issued.status_code == 200, issued.text
    client.headers["Authorization"] = "Bearer " + issued.json()["token"]
    return {"X-Vault-CSRF": csrf}


async def connect_plugin_async(client):
    registration = await client.post(
        "/api/v1/auth/register",
        json={"email": "plugin-owner@example.com", "password": "Password123"},
    )
    if registration.status_code == 409:
        registration = await client.post(
            "/api/v1/auth/login",
            json={"email": "plugin-owner@example.com", "password": "Password123"},
        )
    assert registration.status_code in (200, 201), registration.text
    client.headers["X-Vault-CSRF"] = registration.json()["csrf_token"]
    issued = await client.post("/api/v1/auth/plugin-token")
    assert issued.status_code == 200, issued.text
    client.headers["Authorization"] = "Bearer " + issued.json()["token"]
