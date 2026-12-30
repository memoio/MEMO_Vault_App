"""Vault 调用 Gateway 服务端接口的服务认证、JWS 回调签名与事件 Outbox 重试。"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import jwt
from cryptography.hazmat.primitives import serialization

from .canonical import sha256_hex, utc_now_rfc3339
from .config import GatewayIntegrationConfig

SCOPE_AUTHORIZATION_READ = "vault.integration.authorization.read"
SCOPE_EVENTS_WRITE = "vault.integration.events.write"
SCOPE_ORDERS_READ = "vault.integration.orders.read"
SCOPE_SUBCALLS_INVOKE = "vault.integration.subcalls.invoke"
SCOPE_TRANSFERS_READ = "vault.integration.transfers.read"

JWT_BEARER_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"

DEFAULT_TIMEOUT_SECONDS = 10.0
TOKEN_REFRESH_SKEW_SECONDS = 30
MAX_EVENT_RETRIES = 8


class GatewayServiceError(Exception):
    """调用 Gateway 服务端接口失败时抛出的统一异常。"""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable


def _load_private_key(private_key_pem: str | bytes | Any) -> Any:
    """加载 PEM RSA 私钥；允许直接传入已加载的私钥对象。"""
    if isinstance(private_key_pem, str):
        raw = private_key_pem.encode("utf-8")
    elif isinstance(private_key_pem, (bytes, bytearray)):
        raw = bytes(private_key_pem)
    else:
        return private_key_pem
    try:
        return serialization.load_pem_private_key(raw, password=None)
    except Exception as exc:
        raise ValueError("Invalid PEM private key.") from exc


def create_private_key_jwt_assertion(
    *,
    client_id: str,
    token_endpoint: str,
    private_key_pem: str | bytes,
    kid: str,
    ttl_seconds: int = 60,
) -> str:
    """生成 OAuth2 private_key_jwt 客户端断言（RS256）。"""
    if not client_id:
        raise ValueError("client_id is required.")
    if not token_endpoint:
        raise ValueError("token_endpoint is required.")
    if not kid:
        raise ValueError("kid is required.")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive.")
    now = int(time.time())
    claims = {
        "iss": client_id,
        "sub": client_id,
        "aud": token_endpoint,
        "iat": now,
        "exp": now + ttl_seconds,
        "jti": str(uuid.uuid4()),
    }
    private_key = _load_private_key(private_key_pem)
    return jwt.encode(
        claims,
        private_key,
        algorithm="RS256",
        headers={"kid": kid},
    )


def sign_vault_event_jws(
    *,
    private_key_pem: str | bytes,
    kid: str,
    event_id: str,
    timestamp: str,
    nonce: str,
    body_sha256: str,
) -> str:
    """生成绑定事件 ID、时间戳、Nonce 和请求体摘要的 RS256 紧凑 JWS。"""
    for field_name, value in (
        ("kid", kid),
        ("event_id", event_id),
        ("timestamp", timestamp),
        ("nonce", nonce),
        ("body_sha256", body_sha256),
    ):
        if not isinstance(value, str) or not value:
            raise ValueError(f"{field_name} is required.")
    payload = {
        "event_id": event_id,
        "timestamp": timestamp,
        "nonce": nonce,
        "body_sha256": body_sha256,
    }
    private_key = _load_private_key(private_key_pem)
    return jwt.encode(
        payload,
        private_key,
        algorithm="RS256",
        headers={"kid": kid},
    )


def _format_rfc3339(moment: datetime) -> str:
    """将时间格式化为秒级 UTC RFC 3339 字符串。"""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class GatewayServiceClient:
    """Vault → Gateway 内部服务客户端（服务 Token 缓存与 JWS 事件签名）。"""

    def __init__(
        self,
        config: GatewayIntegrationConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        private_key_pem: str | bytes | None = None,
        kid: str = "vault-service-key-1",
        base_url: str | None = None,
        identity_issuer: str | None = None,
        client_id: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self.kid = kid
        self._private_key_pem = private_key_pem
        self._base_url = (
            base_url or config.gateway_internal_base or "https://gateway.internal"
        ).rstrip("/")
        self._identity_issuer = (
            identity_issuer if identity_issuer is not None else config.identity_issuer
        ).rstrip("/")
        self._client_id = (
            client_id if client_id is not None else config.service_client_id
        )
        self._tokens: dict[str, tuple[str, float]] = {}
        self._token_lock = asyncio.Lock()
        self._owns_http_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            base_url=self._base_url,
            transport=transport,
            timeout=timeout,
        )

    async def aclose(self) -> None:
        if self._owns_http_client and not self._http.is_closed:
            await self._http.aclose()

    async def __aenter__(self) -> GatewayServiceClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _get_private_key_pem(self) -> str | bytes:
        if self._private_key_pem is not None:
            return self._private_key_pem
        key_path = (self.config.service_private_key_path or "").strip()
        if not key_path:
            raise GatewayServiceError(
                status_code=503,
                code="SERVICE_CREDENTIALS_UNAVAILABLE",
                message="Vault service private key is not configured.",
                retryable=False,
            )
        try:
            raw = Path(key_path).read_bytes()
        except OSError as exc:
            raise GatewayServiceError(
                status_code=503,
                code="SERVICE_CREDENTIALS_UNAVAILABLE",
                message="Vault service private key file is unreadable.",
                retryable=False,
            ) from exc
        self._private_key_pem = raw
        return raw

    @staticmethod
    def _raise_for_response(response: httpx.Response) -> None:
        if 200 <= response.status_code < 300:
            return
        code = "UPSTREAM_UNAVAILABLE"
        message = f"Gateway service returned HTTP {response.status_code}."
        retryable = response.status_code >= 500 or response.status_code == 429
        try:
            body = response.json()
        except Exception:
            body = None
        if isinstance(body, dict):
            if isinstance(body.get("code"), str) and body["code"]:
                code = body["code"]
            if isinstance(body.get("message"), str) and body["message"]:
                message = body["message"]
            if isinstance(body.get("retryable"), bool):
                retryable = body["retryable"]
        raise GatewayServiceError(
            status_code=response.status_code,
            code=code,
            message=message,
            retryable=retryable,
        )

    @staticmethod
    def _json_object(response: httpx.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except Exception as exc:
            raise GatewayServiceError(
                status_code=503,
                code="UPSTREAM_UNAVAILABLE",
                message="Gateway service returned invalid JSON.",
                retryable=True,
            ) from exc
        if not isinstance(payload, dict):
            raise GatewayServiceError(
                status_code=503,
                code="UPSTREAM_UNAVAILABLE",
                message="Gateway service returned a non-object JSON payload.",
                retryable=True,
            )
        return payload

    async def _fetch_service_token(self, scope: str) -> tuple[str, int]:
        if not self._identity_issuer or not self._client_id:
            raise GatewayServiceError(
                status_code=503,
                code="SERVICE_TOKEN_UNAVAILABLE",
                message="Vault service identity issuer or client_id is not configured.",
                retryable=True,
            )
        token_endpoint = f"{self._identity_issuer}/oauth2/token"
        assertion = create_private_key_jwt_assertion(
            client_id=self._client_id,
            token_endpoint=token_endpoint,
            private_key_pem=self._get_private_key_pem(),
            kid=self.kid,
        )
        form = {
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "resource": self.config.gateway_integration_resource
            or f"{self._base_url}/v1/integrations/vault",
            "client_assertion_type": JWT_BEARER_ASSERTION_TYPE,
            "client_assertion": assertion,
            "scope": scope,
        }
        try:
            response = await self._http.post(
                token_endpoint,
                data=form,
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise GatewayServiceError(
                status_code=503,
                code="UPSTREAM_UNAVAILABLE",
                message="Gateway identity token endpoint request failed.",
                retryable=True,
            ) from exc
        self._raise_for_response(response)
        payload = self._json_object(response)
        access_token = payload.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise GatewayServiceError(
                status_code=503,
                code="SERVICE_TOKEN_UNAVAILABLE",
                message="Token endpoint response is missing access_token.",
                retryable=True,
            )
        expires_raw = payload.get("expires_in", 300)
        try:
            expires_in = max(0, int(expires_raw))
        except (TypeError, ValueError):
            expires_in = 300
        return access_token, expires_in

    async def get_service_token(self, scope: str) -> str:
        """获取并缓存服务 Access Token（提前 30 秒刷新）。"""
        cached = self._tokens.get(scope)
        if (
            cached is not None
            and time.monotonic() < cached[1] - TOKEN_REFRESH_SKEW_SECONDS
        ):
            return cached[0]
        async with self._token_lock:
            cached = self._tokens.get(scope)
            if (
                cached is not None
                and time.monotonic() < cached[1] - TOKEN_REFRESH_SKEW_SECONDS
            ):
                return cached[0]
            token, expires_in = await self._fetch_service_token(scope)
            self._tokens[scope] = (token, time.monotonic() + expires_in)
            return token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        scope: str,
        json_body: Any | None = None,
        content: bytes | None = None,
        params: dict[str, str] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        token = await self.get_service_token(scope)
        headers: dict[str, str] = {
            "Authorization": f"Bearer {token}",
            "X-Vault-Environment": self.config.environment,
            "X-Vault-Chain-Id": str(self.config.chain_id),
            "Accept": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        try:
            response = await self._http.request(
                method,
                path,
                headers=headers,
                json=json_body,
                content=content,
                params=params,
            )
        except httpx.HTTPError as exc:
            raise GatewayServiceError(
                status_code=503,
                code="UPSTREAM_UNAVAILABLE",
                message="Gateway service request failed.",
                retryable=True,
            ) from exc
        self._raise_for_response(response)
        return response

    async def check_authorization(self, payload: dict[str, Any]) -> dict[str, Any]:
        """检查 Gateway 当前授权状态。"""
        response = await self._request(
            "POST",
            "/v1/integrations/vault/authorization/check",
            scope=SCOPE_AUTHORIZATION_READ,
            json_body=payload,
        )
        return self._json_object(response)

    async def send_event(self, event_payload: dict[str, Any]) -> dict[str, Any]:
        """发送 VaultEvent，每次发送生成新的时间戳、Nonce 与 JWS 签名。"""
        if not isinstance(event_payload, dict):
            raise ValueError("event_payload must be a JSON object.")
        event_id = event_payload.get("event_id")
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("event_payload must include a non-empty event_id.")
        body_bytes = json.dumps(
            event_payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        body_sha256 = sha256_hex(body_bytes)
        timestamp = utc_now_rfc3339()
        nonce = uuid.uuid4().hex
        signature = sign_vault_event_jws(
            private_key_pem=self._get_private_key_pem(),
            kid=self.kid,
            event_id=event_id,
            timestamp=timestamp,
            nonce=nonce,
            body_sha256=body_sha256,
        )
        response = await self._request(
            "POST",
            "/v1/integrations/vault/events",
            scope=SCOPE_EVENTS_WRITE,
            content=body_bytes,
            extra_headers={
                "Content-Type": "application/json",
                "X-Vault-Timestamp": timestamp,
                "X-Vault-Nonce": nonce,
                "X-Vault-Signature": signature,
            },
        )
        return self._json_object(response)

    async def get_order(self, order_id: str, request_id: str) -> dict[str, Any]:
        """核验 Gateway 原订单与当前执行/交付授权。"""
        response = await self._request(
            "GET",
            f"/v1/integrations/vault/orders/{quote(order_id, safe='')}",
            scope=SCOPE_ORDERS_READ,
            params={"request_id": request_id},
        )
        return self._json_object(response)

    async def download_transfer(
        self, transfer_id: str, request_id: str
    ) -> tuple[bytes, str, str]:
        """拉取 Gateway 已核验的暂存文件原字节并校验 X-Content-SHA256。"""
        response = await self._request(
            "GET",
            f"/v1/integrations/vault/transfers/{quote(transfer_id, safe='')}/content",
            scope=SCOPE_TRANSFERS_READ,
            params={"request_id": request_id},
        )
        content = response.content
        header_sha = (response.headers.get("x-content-sha256") or "").strip().lower()
        actual_sha = sha256_hex(content)
        if not header_sha or header_sha != actual_sha:
            raise GatewayServiceError(
                status_code=503,
                code="CONTENT_DIGEST_MISMATCH",
                message="Transfer content does not match X-Content-SHA256 header.",
                retryable=False,
            )
        media_type = response.headers.get("content-type") or "application/octet-stream"
        return content, media_type, header_sha

    async def invoke_subcall(
        self, payload: dict[str, Any], idempotency_key: str
    ) -> dict[str, Any]:
        """经 Gateway 发起带幂等键的服务子调用。"""
        response = await self._request(
            "POST",
            "/v1/integrations/vault/subcalls",
            scope=SCOPE_SUBCALLS_INVOKE,
            json_body=payload,
            extra_headers={"Idempotency-Key": idempotency_key},
        )
        return self._json_object(response)


class GatewayEventOutboxWorker:
    """扫描 gateway_event_outbox 并按指数退避重试上报事件。"""

    def __init__(
        self,
        store: Any,
        client: GatewayServiceClient,
        *,
        backoff_base_seconds: float = 2.0,
        max_backoff_seconds: float = 300.0,
        max_retries: int = MAX_EVENT_RETRIES,
        now_fn: Any | None = None,
    ) -> None:
        # 同时兼容 GatewayIntegrationStore 与根 VaultStore
        self.root_store = getattr(store, "root_store", store)
        self.client = client
        self.backoff_base_seconds = max(0.0, float(backoff_base_seconds))
        self.max_backoff_seconds = max(0.0, float(max_backoff_seconds))
        self.max_retries = max(0, int(max_retries))
        self._now_fn = now_fn

    def _now(self) -> datetime:
        if self._now_fn is not None:
            current = self._now_fn()
            if isinstance(current, datetime):
                if current.tzinfo is None:
                    return current.replace(tzinfo=UTC)
                return current.astimezone(UTC)
            if isinstance(current, str):
                return datetime.strptime(current, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=UTC
                )
        return datetime.now(UTC)

    @staticmethod
    def _error_text(exc: Exception) -> str:
        if isinstance(exc, GatewayServiceError):
            return f"{exc.code}: {exc.message}"
        return f"{type(exc).__name__}: {exc}"

    async def flush_once(self, *, max_batch: int = 20) -> dict[str, int]:
        """扫描到期的 pending 事件并逐条发送；成功 ack，失败退避重试。"""
        stats = {"processed": 0, "acked": 0, "failed": 0, "dead_lettered": 0}
        if max_batch < 1:
            return stats
        now_dt = self._now()
        now_iso = _format_rfc3339(now_dt)
        with self.root_store.connect() as db:
            rows = db.execute(
                """SELECT event_id, request_id, sequence, event_type,
                          payload_json, status, retry_count, next_retry_at,
                          last_error, created_at, acked_at
                   FROM gateway_event_outbox
                   WHERE status = 'pending'
                     AND (next_retry_at IS NULL OR next_retry_at <= ?)
                   ORDER BY sequence ASC, created_at ASC
                   LIMIT ?""",
                (now_iso, int(max_batch)),
            ).fetchall()

        for row in rows:
            stats["processed"] += 1
            event_id = str(row["event_id"])
            payload_json = str(row["payload_json"])
            try:
                payload = json.loads(payload_json)
                if not isinstance(payload, dict):
                    raise ValueError("Outbox payload_json is not a JSON object.")
                if str(payload.get("event_id")) != event_id:
                    raise ValueError("Outbox payload event_id mismatch.")
                response = await self.client.send_event(payload)
                if (
                    not isinstance(response, dict)
                    or response.get("accepted") is not True
                ):
                    raise GatewayServiceError(
                        status_code=503,
                        code="EVENT_NOT_ACCEPTED",
                        message="Gateway did not acknowledge the event.",
                        retryable=True,
                    )
                accepted_id = response.get("event_id")
                if accepted_id is not None and str(accepted_id) != event_id:
                    raise GatewayServiceError(
                        status_code=503,
                        code="EVENT_ACK_MISMATCH",
                        message="Gateway acknowledged a different event_id.",
                        retryable=False,
                    )
            except Exception as exc:
                error_text = self._error_text(exc)[:500]
                new_retry_count = int(row["retry_count"] or 0) + 1
                if new_retry_count > self.max_retries:
                    status = "dead_letter"
                    next_retry_at: str | None = None
                    stats["dead_lettered"] += 1
                else:
                    status = "pending"
                    delay = min(
                        self.max_backoff_seconds,
                        self.backoff_base_seconds * (2 ** (new_retry_count - 1)),
                    )
                    next_retry_at = _format_rfc3339(now_dt + timedelta(seconds=delay))
                stats["failed"] += 1
                with self.root_store.connect() as db:
                    db.execute(
                        """UPDATE gateway_event_outbox
                           SET status = ?, retry_count = ?, next_retry_at = ?,
                               last_error = ?
                           WHERE event_id = ? AND status = 'pending'""",
                        (
                            status,
                            new_retry_count,
                            next_retry_at,
                            error_text,
                            event_id,
                        ),
                    )
                continue

            # 成功确认：仅更新 ack 状态，保持原 event_id 与 payload_json 不变
            with self.root_store.connect() as db:
                db.execute(
                    """UPDATE gateway_event_outbox
                       SET status = 'acked', acked_at = ?,
                           next_retry_at = NULL, last_error = NULL
                       WHERE event_id = ?""",
                    (now_iso, event_id),
                )
            stats["acked"] += 1

        return stats

    async def run_loop(
        self,
        stop_event: asyncio.Event,
        *,
        poll_interval_seconds: float = 5.0,
        max_batch: int = 20,
    ) -> None:
        """后台周期扫描 Outbox 并退避重试上报，直到收到停止信号。"""
        interval = max(0.2, float(poll_interval_seconds))
        while not stop_event.is_set():
            try:
                await self.flush_once(max_batch=max_batch)
            except asyncio.CancelledError:
                raise
            except Exception:
                # 单轮异常不终止后台协程，等待下个周期重试
                pass
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except TimeoutError:
                continue
