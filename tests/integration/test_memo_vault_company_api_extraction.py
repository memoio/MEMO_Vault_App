"""Integration tests: P1 company OpenAI-compatible candidate extraction & retry."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from everos.component.llm import reset_memo_vault_candidate_client
from everos.config import load_settings
from everos.entrypoints.api.app import create_app
from everos.entrypoints.memo_vault.app import app as vault_app
from tests.unit.entrypoints.memo_vault.auth_helpers import connect_plugin_async


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _MockCompanyState:
    def __init__(self, *, expected_api_key: str, evidence_text: str) -> None:
        self.expected_api_key = expected_api_key
        self.evidence_text = evidence_text
        self.mode = "ok"
        self.requests: list[dict[str, Any]] = []


def _start_mock_openai_server(state: _MockCompanyState) -> tuple[str, ThreadingHTTPServer]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:  # noqa: N802
            if not self.path.endswith("/chat/completions"):
                self._send_json(404, {"error": {"message": f"Unknown path {self.path}"}})
                return

            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            auth = self.headers.get("Authorization", "")
            state.requests.append(
                {
                    "path": self.path,
                    "auth_ok": auth == f"Bearer {state.expected_api_key}",
                    "model": body.get("model"),
                    "response_format": body.get("response_format"),
                }
            )
            if auth != f"Bearer {state.expected_api_key}":
                self._send_json(401, {"error": {"message": "Invalid API key"}})
                return

            if body.get("response_format") == {"type": "json_object"} and (
                body.get("thinking") != {"type": "disabled"}
                or "JSON object" not in body["messages"][0]["content"]
            ):
                self._send_json(400, {"error": {"message": "Invalid DeepSeek JSON request"}})
                return

            if state.mode == "rate_limit":
                self._send_json(
                    429,
                    {"error": {"message": "Too many requests", "type": "rate_limit_error"}},
                )
                return
            if state.mode == "timeout":
                time.sleep(1.2)
                self._send_json(
                    200,
                    {
                        "id": "chatcmpl-late",
                        "object": "chat.completion",
                        "created": 1700000000,
                        "model": body.get("model", "corp-model"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "{}"},
                                "finish_reason": "stop",
                            }
                        ],
                    },
                )
                return
            if state.mode == "malformed_json":
                content = '{"reasoning": "truncated'
            else:
                response_format = body.get("response_format") or {}
                schema_name = (
                    ((response_format.get("json_schema") or {}).get("name"))
                    if isinstance(response_format, dict)
                    else None
                )
                if response_format == {"type": "json_object"}:
                    prefix = body["messages"][0]["content"].split(" JSON schema:", 1)[0]
                    schema_name = prefix.rsplit(" ", 1)[-1]
                if schema_name == "_BoundaryOutput":
                    content = json.dumps(
                        {
                            "reasoning": "Single coherent topic about answer preferences.",
                            "boundaries": [],
                            "should_wait": False,
                        }
                    )
                elif schema_name == "_EpisodeOutput":
                    content = json.dumps(
                        {
                            "title": "回答偏好沟通记录",
                            "content": "用户明确说明希望技术回复简洁且结构清晰，并要求导出记录附带来源引用。",
                        },
                        ensure_ascii=False,
                    )
                else:
                    content = json.dumps(
                        {
                            "explicit_info": [
                                {
                                    "category": "偏好",
                                    "description": "The user prefers concise technical answers with clear structure.",
                                    "evidence": state.evidence_text,
                                }
                            ],
                            "implicit_traits": [],
                        },
                        ensure_ascii=False,
                    )

            self._send_json(
                200,
                {
                    "id": "chatcmpl-mock",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": body.get("model", "corp-model"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 32, "completion_tokens": 24, "total_tokens": 56},
                },
            )

    port = _free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{port}/v1", server


def _start_poison_llm_server(hits: list[str]) -> tuple[str, ThreadingHTTPServer]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            hits.append(self.path)
            raw = b'{"error": {"message": "Local small model fallback is forbidden"}}'
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    port = _free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{port}/v1", server


@pytest.fixture(params=["openai_compatible", "deepseek"])
def everos_http_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[dict[str, Any]]:
    evidence_text = "Please keep technical replies concise and structured."
    company_state = _MockCompanyState(
        expected_api_key="corp-secret-token-123",
        evidence_text=evidence_text,
    )
    poison_hits: list[str] = []
    company_url, company_srv = _start_mock_openai_server(company_state)
    poison_url, poison_srv = _start_poison_llm_server(poison_hits)

    monkeypatch.setenv("MEMO_VAULT_PUBLIC_DEMO", "0")
    monkeypatch.setenv("MEMO_VAULT_REQUIRE_PACK_PAYMENT", "0")
    monkeypatch.setenv("MEMO_VAULT_REQUIRE_MCP_DELIVERY_PAYMENT", "0")
    monkeypatch.setenv("EVEROS_ROOT", str(tmp_path / "everos_root"))
    monkeypatch.setenv("MEMO_VAULT_DATA_DIR", str(tmp_path / "vault_data"))

    # 配置本地 [llm] 与旧 qwen 参数作为“投毒对照”：绝不能被候选抽取命中或覆盖。
    monkeypatch.setenv("EVEROS_LLM__BASE_URL", poison_url)
    monkeypatch.setenv("EVEROS_LLM__API_KEY", "local-poison-key")
    monkeypatch.setenv("EVEROS_LLM__MODEL", "qwen2.5:3b-local-poison")
    monkeypatch.setenv("EVEROS_MEMO_VAULT_CANDIDATES__QWEN_MODEL", "qwen2.5:3b-legacy")
    monkeypatch.setenv("EVEROS_MEMO_VAULT_CANDIDATES__QWEN_CONTEXT_TOKENS", "8192")

    # 配置公司统一 OpenAI 兼容抽取 API。
    monkeypatch.setenv("EVEROS_MEMO_VAULT_CANDIDATES__PROTOCOL", request.param)
    monkeypatch.setenv("EVEROS_MEMO_VAULT_CANDIDATES__BASE_URL", company_url)
    monkeypatch.setenv("EVEROS_MEMO_VAULT_CANDIDATES__MODEL", "corp-memory-extractor-v1")
    monkeypatch.setenv("MEMO_VAULT_COMPANY_API_KEY", "corp-secret-token-123")
    monkeypatch.setenv("EVEROS_MEMO_VAULT_CANDIDATES__TIMEOUT_SECONDS", "5.0")
    monkeypatch.setenv("EVEROS_MEMO_VAULT_CANDIDATES__MAX_RETRIES", "0")
    load_settings.cache_clear()
    reset_memo_vault_candidate_client()

    port = _free_port()
    everos_app = create_app(lifespan_providers=[])
    config = uvicorn.Config(everos_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            try:
                resp = httpx.get(f"http://127.0.0.1:{port}/health", timeout=0.5)
                if resp.status_code == 200:
                    break
            except Exception:
                time.sleep(0.05)
        else:
            raise RuntimeError("Loopback EverOS server did not become healthy in time.")

        everos_url = f"http://127.0.0.1:{port}"
        monkeypatch.setenv("MEMO_VAULT_EVEROS_URL", everos_url)
        yield {
            "everos_url": everos_url,
            "company_url": company_url,
            "company_state": company_state,
            "protocol": request.param,
            "poison_hits": poison_hits,
            "evidence_text": evidence_text,
            "tmp_path": tmp_path,
        }
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        company_srv.shutdown()
        company_srv.server_close()
        poison_srv.shutdown()
        poison_srv.server_close()
        load_settings.cache_clear()
        reset_memo_vault_candidate_client()


def test_web_import_and_confirm_uses_company_api_without_local_fallback(
    everos_http_server: dict[str, Any],
) -> None:
    company_state: _MockCompanyState = everos_http_server["company_state"]
    poison_hits: list[str] = everos_http_server["poison_hits"]
    evidence_text: str = everos_http_server["evidence_text"]

    async def scenario() -> None:
        async with vault_app.router.lifespan_context(vault_app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=vault_app), base_url="http://127.0.0.1"
        ) as client:
            await connect_plugin_async(client)
            csrf = client.headers["X-Vault-CSRF"]

            raw_chat = json.dumps(
                {
                    "messages": [
                        {"role": "user", "content": evidence_text, "timestamp": 1700000001000},
                        {
                            "role": "assistant",
                            "content": "Understood, I will keep answers concise and structured.",
                            "timestamp": 1700000002000,
                        },
                    ]
                }
            ).encode("utf-8")
            preview = await client.post(
                "/api/v1/imports/preview",
                headers={"X-Vault-CSRF": csrf},
                files={"file": ("web-chat.json", raw_chat, "application/json")},
                data={"source_type": "generic"},
            )
            assert preview.status_code == 200, preview.text
            preview_id = preview.json()["data"]["preview_id"]

            committed = await client.post(
                "/api/v1/imports/commit",
                headers={"X-Vault-CSRF": csrf},
                json={"preview_id": preview_id, "project_id": "personal"},
            )
            assert committed.status_code == 200, committed.text
            batch_id = committed.json()["data"]["batch_id"]

            extracted = await client.post(
                f"/api/v1/imports/{batch_id}/extract",
                headers={"X-Vault-CSRF": csrf},
            )
            assert extracted.status_code == 200, extracted.text
            ext_data = extracted.json()["data"]
            assert ext_data["status"] == "extracted"
            assert ext_data["method"] == "company_api"
            assert ext_data["model"] == "corp-memory-extractor-v1"
            assert ext_data["candidate_count"] >= 1

            status_res = await client.get(
                f"/api/v1/imports/{batch_id}/status",
                headers={"X-Vault-CSRF": csrf},
            )
            assert status_res.status_code == 200
            status_data = status_res.json()["data"]
            assert status_data["extraction_status"] == "extracted"
            assert status_data["extraction_method"] == "company_api"

            cand_res = await client.get(
                f"/api/v1/candidates?status=pending&batch_id={batch_id}",
                headers={"X-Vault-CSRF": csrf},
            )
            assert cand_res.status_code == 200
            candidates = cand_res.json()["data"]["candidates"]
            assert candidates
            target_cand = candidates[0]
            assert target_cand["evidence_status"] == "valid"
            assert target_cand["evidence"]

            confirmed = await client.post(
                f"/api/v1/candidates/{target_cand['id']}/confirm",
                headers={"X-Vault-CSRF": csrf},
                json={
                    "revision": target_cand["revision"],
                    "kind": target_cand["kind"],
                    "namespace": "personal",
                    "external_use": "ask",
                    "validity_days": 30,
                    "evidence_kind": "human_verified",
                },
            )
            assert confirmed.status_code == 200, confirmed.text
            assert confirmed.json()["data"]["status"] == "confirmed"

    asyncio.run(scenario())

    assert len(company_state.requests) >= 3
    assert all(req["auth_ok"] for req in company_state.requests)
    assert all(req["model"] == "corp-memory-extractor-v1" for req in company_state.requests)
    if everos_http_server["protocol"] == "deepseek":
        assert all(
            req["response_format"] == {"type": "json_object"} for req in company_state.requests
        )
    assert poison_hits == []


def test_plugin_ingest_extract_uses_company_api_with_source_evidence(
    everos_http_server: dict[str, Any],
) -> None:
    company_state: _MockCompanyState = everos_http_server["company_state"]
    poison_hits: list[str] = everos_http_server["poison_hits"]
    evidence_text: str = everos_http_server["evidence_text"]

    async def scenario() -> None:
        async with vault_app.router.lifespan_context(vault_app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=vault_app), base_url="http://127.0.0.1"
        ) as client:
            await connect_plugin_async(client)
            csrf = client.headers["X-Vault-CSRF"]

            ingest = await client.post(
                "/api/v1/plugin/agent-vault/records",
                json={
                    "project_id": "personal",
                    "payload": {
                        "schema_version": "memo-plugins.capture/1",
                        "request_id": "req-company-api-plugin-1",
                        "record_type": "agent_conversation",
                        "captured_at": "2026-12-14T08:00:00.000Z",
                        "client": {"name": "memo-plugins", "version": "0.1.0"},
                        "source": {
                            "kind": "ai_platform",
                            "platform": "chatgpt",
                            "url": "https://chatgpt.com/c/company-api-test",
                            "title": "Plugin capture test",
                            "conversation_id": "conv-company-api-1",
                        },
                        "capture": {
                            "mode": "conversation",
                            "scope": "2 messages",
                            "status": "complete",
                            "truncated": False,
                            "total_units": 2,
                            "selected_units": 2,
                        },
                        "messages": [
                            {
                                "id": "pm1",
                                "source_message_id": "spm1",
                                "order": 1,
                                "role": "user",
                                "content": evidence_text,
                            },
                            {
                                "id": "pm2",
                                "source_message_id": "spm2",
                                "order": 2,
                                "role": "assistant",
                                "content": "Noted. I will format technical replies cleanly.",
                            },
                        ],
                    },
                },
            )
            assert ingest.status_code == 201, ingest.text
            batch_id = ingest.json()["data"]["batch_id"]

            ext = await client.post("/api/v1/plugin/deliveries/req-company-api-plugin-1/extract")
            assert ext.status_code == 202, ext.text

            status_data: dict[str, Any] = {}
            for _ in range(150):
                status_res = await client.get("/api/v1/plugin/deliveries/req-company-api-plugin-1")
                assert status_res.status_code == 200
                status_data = status_res.json()["data"]
                if status_data["extraction_status"] == "extracted":
                    break
                if status_data["extraction_status"] == "failed":
                    pytest.fail(f"Plugin extraction failed unexpectedly: {status_data}")
                await asyncio.sleep(0.05)

            assert status_data["extraction_status"] == "extracted"
            assert status_data["candidate_count"] >= 1

            batch_status = await client.get(
                f"/api/v1/imports/{batch_id}/status",
                headers={"X-Vault-CSRF": csrf},
            )
            assert batch_status.status_code == 200
            assert batch_status.json()["data"]["extraction_method"] == "company_api"

            cand_res = await client.get(
                f"/api/v1/candidates?status=pending&batch_id={batch_id}",
                headers={"X-Vault-CSRF": csrf},
            )
            assert cand_res.status_code == 200
            candidates = cand_res.json()["data"]["candidates"]
            assert candidates
            assert candidates[0]["evidence_status"] == "valid"

    asyncio.run(scenario())

    assert len(company_state.requests) >= 3
    assert all(req["model"] == "corp-memory-extractor-v1" for req in company_state.requests)
    assert poison_hits == []


def test_failures_preserve_raw_archive_without_fallback_and_recover_on_retry(
    everos_http_server: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    company_state: _MockCompanyState = everos_http_server["company_state"]
    poison_hits: list[str] = everos_http_server["poison_hits"]
    evidence_text: str = everos_http_server["evidence_text"]

    async def scenario() -> None:
        async with vault_app.router.lifespan_context(vault_app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=vault_app), base_url="http://127.0.0.1"
        ) as client:
            await connect_plugin_async(client)
            csrf = client.headers["X-Vault-CSRF"]

            raw_chat = json.dumps(
                {
                    "messages": [
                        {"role": "user", "content": evidence_text, "timestamp": 1700000001000},
                        {"role": "assistant", "content": "Got it.", "timestamp": 1700000002000},
                    ]
                }
            ).encode("utf-8")
            preview = await client.post(
                "/api/v1/imports/preview",
                headers={"X-Vault-CSRF": csrf},
                files={"file": ("retry-chat.json", raw_chat, "application/json")},
                data={"source_type": "generic"},
            )
            assert preview.status_code == 200
            committed = await client.post(
                "/api/v1/imports/commit",
                headers={"X-Vault-CSRF": csrf},
                json={"preview_id": preview.json()["data"]["preview_id"], "project_id": "personal"},
            )
            assert committed.status_code == 200
            batch_id = committed.json()["data"]["batch_id"]

            # 1) 缺配置：清空 API Key -> 返回 422 且不落候选、原文可读
            monkeypatch.delenv("MEMO_VAULT_COMPANY_API_KEY", raising=False)
            load_settings.cache_clear()
            reset_memo_vault_candidate_client()
            missing_res = await client.post(
                f"/api/v1/imports/{batch_id}/extract",
                headers={"X-Vault-CSRF": csrf},
            )
            assert missing_res.status_code == 422, missing_res.text

            # 恢复密钥；依次测试 429 限流、超时、畸形 JSON
            monkeypatch.setenv("MEMO_VAULT_COMPANY_API_KEY", "corp-secret-token-123")
            monkeypatch.setenv("EVEROS_MEMO_VAULT_CANDIDATES__TIMEOUT_SECONDS", "0.35")
            load_settings.cache_clear()
            reset_memo_vault_candidate_client()

            for fail_mode in ("rate_limit", "timeout", "malformed_json"):
                company_state.mode = fail_mode
                failed_res = await client.post(
                    f"/api/v1/imports/{batch_id}/extract",
                    headers={"X-Vault-CSRF": csrf},
                )
                assert failed_res.status_code == 503, f"mode={fail_mode}: {failed_res.text}"

                status_res = await client.get(
                    f"/api/v1/imports/{batch_id}/status",
                    headers={"X-Vault-CSRF": csrf},
                )
                assert status_res.status_code == 200
                status_data = status_res.json()["data"]
                assert status_data["extraction_status"] == "failed"
                assert status_data["candidate_count"] == 0

                inv_res = await client.get(
                    f"/api/v1/imports/{batch_id}/content-inventory",
                    headers={"X-Vault-CSRF": csrf},
                )
                assert inv_res.status_code == 200
                assert inv_res.json()["data"]["tracks"]["conversation"] >= 2
                # 验证本地归档消息表原文完好可读
                import contextlib
                import sqlite3
                db_files = list((everos_http_server["tmp_path"] / "vault_data").rglob("vault.sqlite3"))
                assert db_files
                with contextlib.closing(sqlite3.connect(db_files[0])) as conn:
                    raw_contents = [
                        row[0]
                        for row in conn.execute(
                            "SELECT content FROM normalized_messages WHERE batch_id = ?",
                            (batch_id,),
                        ).fetchall()
                    ]
                assert any(evidence_text in text for text in raw_contents)

            # 2) 恢复正常模式并对同一批次重试
            company_state.mode = "ok"
            monkeypatch.setenv("EVEROS_MEMO_VAULT_CANDIDATES__TIMEOUT_SECONDS", "5.0")
            load_settings.cache_clear()
            reset_memo_vault_candidate_client()

            retry_ok = await client.post(
                f"/api/v1/imports/{batch_id}/extract",
                headers={"X-Vault-CSRF": csrf},
            )
            assert retry_ok.status_code == 200, retry_ok.text
            assert retry_ok.json()["data"]["method"] == "company_api"

            status_after = await client.get(
                f"/api/v1/imports/{batch_id}/status",
                headers={"X-Vault-CSRF": csrf},
            )
            assert status_after.status_code == 200
            assert status_after.json()["data"]["extraction_status"] == "extracted"
            assert status_after.json()["data"]["extraction_method"] == "company_api"
            assert status_after.json()["data"]["candidate_count"] >= 1

            cands = await client.get(
                f"/api/v1/candidates?status=pending&batch_id={batch_id}",
                headers={"X-Vault-CSRF": csrf},
            )
            assert cands.status_code == 200
            cand_ids = [c["id"] for c in cands.json()["data"]["candidates"]]
            assert len(cand_ids) == len(set(cand_ids))

    asyncio.run(scenario())

    assert poison_hits == []
