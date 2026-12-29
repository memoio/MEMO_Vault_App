"""Email/password authentication, persistent HTTP-only sessions, and CSRF protection."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.base import BaseHTTPMiddleware

from everos.component.utils.datetime import get_utc_now

from . import contract_payment
from .binance_web3_client import BinanceWeb3PaymentClient
from .storage import IdentityConflictError, VaultStore
from .wallet_verify import WalletSignatureError, verify_wallet_signature

COOKIE = "memo_vault_owner"
SESSION_TTL_SECONDS = 24 * 3600
DEFAULT_ORIGINS = [
    "http://127.0.0.1:5173",
    "http://localhost:5173",
    "http://127.0.0.1:8765",
    "http://localhost:8765",
]
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PUBLIC_AUTH_PATHS = frozenset(
    {
        "/api/v1/auth/session",
        "/api/v1/auth/register",
        "/api/v1/auth/handoff/exchange",
        "/api/v1/auth/wallet/challenge",
        "/api/v1/auth/wallet/verify",
        "/api/v1/auth/agent-id/lookup",
        "/api/v1/auth/agent-id/check",
        "/api/v1/auth/agent-id/quick-register",
        "/api/v1/auth/agent-id/register",
        "/api/v1/auth/agent-id/payment",
        "/api/v1/auth/agent-id/complete",
        "/api/v1/auth/login",
        "/api/v1/auth/logout",
    }
)


class EmailAuthRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=8, max_length=128)


class AgentIdLookupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=3, max_length=64)


class AgentIdRegistrationRequest(AgentIdLookupRequest):
    password: str = Field(min_length=8, max_length=128)


class RegistrationPaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    registration_id: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=8, max_length=128)
    payer_address: str = Field(pattern=r"^0x[a-fA-F0-9]{40}$")


class RegistrationCompleteRequest(RegistrationPaymentRequest):
    tx_hash: str = Field(pattern=r"^0x[a-fA-F0-9]{64}$")


class HandoffExchangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=8, max_length=256)
    flow: str = Field(default="plugin_vault_login", min_length=1, max_length=64)


class WalletChallengeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    wallet_address: str = Field(pattern=r"^0x[a-fA-F0-9]{40}$")


class WalletVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    wallet_address: str = Field(pattern=r"^0x[a-fA-F0-9]{40}$")
    nonce: str = Field(min_length=16, max_length=128)
    signature: str = Field(pattern=r"^0x[a-fA-F0-9]{130}$")


class PluginTokenRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    auth_env: str = Field(default="", max_length=128)
    external_uid: str = Field(default="", max_length=255)


class AccountLinkApproveRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    challenge_id: str = Field(min_length=1, max_length=128)


async def lookup_agent_id(name: str) -> bool:
    return await BinanceWeb3PaymentClient().lookup_agent_id(name)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 16384, 8, 1
    derived = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32
    )
    return f"scrypt${n}${r}${p}${salt.hex()}${derived.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n_str, r_str, p_str, salt_hex, hash_hex = encoded.split("$")
        if scheme != "scrypt":
            return False
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n_str),
            r=int(r_str),
            p=int(p_str),
            dklen=32,
        )
        return hmac.compare_digest(derived.hex(), hash_hex)
    except (ValueError, TypeError):
        return False


def normalize_email(raw_email: str) -> str | None:
    email = raw_email.strip().lower()
    if len(email) > 254 or not EMAIL_PATTERN.match(email):
        return None
    return email


class OwnerSecurity:
    def __init__(
        self,
        data_dir: Path,
        *,
        store: VaultStore | None = None,
        allowed_origins: list[str] | None = None,
    ) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        # Internal server-side secret for CSRF HMAC and encrypted grant credential storage.
        self.bootstrap_path = data_dir / "owner-bootstrap.token"
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(
                self.bootstrap_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
                0o600,
            )
        except FileExistsError:
            info = self.bootstrap_path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Invalid internal server secret") from None
            fd = os.open(self.bootstrap_path, os.O_RDONLY | nofollow)
            with os.fdopen(fd) as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    raise ValueError("Invalid internal server secret") from None
                self.secret = stream.read().strip()
            if not self.secret.startswith("mvo_") or len(self.secret) < 40:
                raise ValueError("Invalid internal server secret") from None
        else:
            self.secret = "mvo_" + secrets.token_urlsafe(32)
            with os.fdopen(fd, "w") as stream:
                stream.write(self.secret + "\n")

        if store is None:
            store = VaultStore(data_dir)
            store.initialize()
        self.store = store

        self.allowed_origins = allowed_origins or os.environ.get(
            "MEMO_VAULT_UI_ORIGINS", ",".join(DEFAULT_ORIGINS)
        ).split(",")
        self.allowed_hosts = {"localhost", "127.0.0.1", "::1"} | {
            urlsplit(o).hostname for o in self.allowed_origins
        }
        self.public_demo = os.environ.get("MEMO_VAULT_PUBLIC_DEMO", "0") == "1"
        self.attempts: dict[str, deque[float]] = defaultdict(deque)

    def origin_allowed(self, request: Request) -> bool:
        origin = request.headers.get("origin")
        return (
            request.url.hostname in self.allowed_hosts
            and (not origin or origin in self.allowed_origins)
            and request.headers.get("sec-fetch-site") != "cross-site"
        )

    def csrf(self, cookie: str) -> str:
        return hmac.new(
            self.secret.encode(), cookie.encode(), hashlib.sha256
        ).hexdigest()

    @staticmethod
    def _hash_cookie(cookie: str) -> str:
        return hashlib.sha256(cookie.encode()).hexdigest()

    def current_user(self, request: Request) -> dict[str, str] | None:
        cookie = request.cookies.get(COOKIE, "")
        if not cookie:
            return None
        return self.store.get_auth_session(
            self._hash_cookie(cookie), now_ts=get_utc_now().timestamp()
        )

    @property
    def demo_access(self) -> bool:
        """A demo flag must never expose a registered account's data anonymously."""
        if not self.public_demo:
            return False
        with self.store.connect() as db:
            return (
                db.execute("SELECT 1 FROM vault_email_users LIMIT 1").fetchone() is None
            )

    def authenticated(self, request: Request) -> bool:
        if self.demo_access:
            return True
        return self.current_user(request) is not None

    def _is_plugin_request(self, request: Request) -> bool:
        path = request.url.path
        if path.startswith("/api/v1/plugin/"):
            return True
        if path == "/api/v1/projects" and request.method in {"GET", "OPTIONS"}:
            origin = request.headers.get("origin", "")
            if (
                origin.startswith("chrome-extension://")
                or request.headers.get("x-memo-plugin-client") == "memo-plugins"
            ):
                return True
        return False

    def check(self, request: Request) -> int | None:
        if self._is_plugin_request(request):
            token = request.headers.get("authorization", "")
            if token.startswith("Bearer mvp_") and len(token) < 256:
                if (
                    self.store.plugin_token_user(self._hash_cookie(token[7:]))
                    is not None
                ):
                    return None
            # Cookie-based plugin access follows the normal origin and CSRF rules.
        if not self.origin_allowed(request):
            return 403
        if not self.authenticated(request):
            return 401
        if request.method not in {"GET", "HEAD", "OPTIONS"} and not hmac.compare_digest(
            request.headers.get("x-vault-csrf", ""),
            self.csrf(request.cookies.get(COOKIE, "")),
        ):
            return 403
        return None

    def _check_rate_limit(self, request: Request) -> bool:
        now = get_utc_now().timestamp()
        address = request.client.host if request.client else "local"
        attempts = self.attempts[address]
        while attempts and attempts[0] < now - 60:
            attempts.popleft()
        if len(attempts) >= 10:
            return False
        attempts.append(now)
        return True

    def issue_session_response(
        self,
        request: Request,
        user: dict[str, str],
        *,
        status_code: int = 200,
    ) -> JSONResponse:
        now_dt = get_utc_now()
        now_ts = now_dt.timestamp()
        cookie = secrets.token_urlsafe(32)
        self.store.create_auth_session(
            token_hash=self._hash_cookie(cookie),
            user_id=user["id"],
            email=user["email"],
            display_name=user.get("display_name", ""),
            created_at=now_dt.isoformat(),
            expires_at=now_ts + SESSION_TTL_SECONDS,
            now_ts=now_ts,
        )
        response = JSONResponse(
            {
                "authenticated": True,
                "csrf_token": self.csrf(cookie),
                "memo_agent_claim": self.store.get_memo_agent_claim(user["id"]),
                "identities": self.store.get_user_identities(user["id"]),
                "user": {
                    "id": user["id"],
                    "email": user["email"],
                    "display_name": user.get("display_name", ""),
                },
            },
            status_code=status_code,
            headers={"Cache-Control": "no-store"},
        )
        response.set_cookie(
            COOKIE,
            cookie,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            max_age=SESSION_TTL_SECONDS,
        )
        return response


class OwnerMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.url.path.startswith("/api/v1/integrations/gateway"):
            # Gateway 私有适配接口由专属 RS256 委托 JWT 校验器接管，不走浏览器 Cookie/CSRF
            return await call_next(request)
        security = getattr(request.app.state, "owner_security", None)
        if request.url.path not in PUBLIC_AUTH_PATHS:
            status = security.check(request) if security is not None else 503
            if status:
                return JSONResponse(
                    {
                        "detail": {
                            "code": "OWNER_AUTH_REQUIRED",
                            "message": "Authentication required.",
                        }
                    },
                    status_code=status,
                    headers={"Cache-Control": "no-store"},
                )
        if request.url.path not in PUBLIC_AUTH_PATHS and not security.demo_access:
            user = security.current_user(request)
            if security._is_plugin_request(request):
                auth_header = request.headers.get("authorization", "")
                if auth_header.startswith("Bearer mvp_"):
                    user = security.store.plugin_token_user(
                        security._hash_cookie(auth_header[7:])
                    )
            if user is None:
                return JSONResponse(
                    {"detail": "Authentication required"}, status_code=401
                )
            expected_user = request.headers.get("x-vault-user")
            if expected_user and expected_user != user["id"]:
                return JSONResponse(
                    {
                        "detail": {
                            "code": "ACCOUNT_CHANGED",
                            "message": "Account changed; reload session",
                        }
                    },
                    status_code=401,
                )
            from .tenancy import manager

            request.scope["app"] = manager(request.app).for_user(user["id"])
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response


def install_owner_security(app: FastAPI) -> None:
    app.add_middleware(OwnerMiddleware)

    @app.post("/api/v1/auth/account-link/approve")
    async def approve_account_link(
        body: AccountLinkApproveRequest, request: Request
    ):
        """由已登录的历史 Vault 账号本人审批历史账号关联挑战。"""
        from .gateway_integration.ops_account_link import (
            approve_account_link_challenge,
        )
        from .gateway_integration.schemas import GatewayContractError

        security = getattr(request.app.state, "owner_security", None)
        if security is None:
            return JSONResponse(
                {"detail": {"code": "ACCESS_DENIED", "message": "Access denied."}},
                status_code=403,
            )
        user = security.current_user(request)
        if user is None:
            return JSONResponse(
                {
                    "detail": {
                        "code": "OWNER_AUTH_REQUIRED",
                        "message": "Authentication required.",
                    }
                },
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        try:
            result = approve_account_link_challenge(
                security.store,
                challenge_id=body.challenge_id,
                approved_by_user_id=str(user["id"]),
                request_id=f"http-{secrets.token_hex(8)}",
            )
        except GatewayContractError as exc:
            return JSONResponse(
                {"detail": {"code": exc.code, "message": exc.message}},
                status_code=exc.status_code,
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/auth/plugin-token")
    async def create_plugin_token(request: Request):
        security = request.app.state.owner_security
        user = security.current_user(request)
        if user is None:
            raise HTTPException(401, detail="Authentication required")
        auth_env = ""
        external_uid = ""
        raw_body = await request.body()
        if raw_body.strip():
            try:
                parsed = PluginTokenRequest.model_validate_json(raw_body)
            except Exception as exc:
                raise HTTPException(422, detail="Invalid plugin token metadata") from exc
            auth_env = parsed.auth_env
            external_uid = parsed.external_uid
        token = "mvp_" + secrets.token_urlsafe(32)
        security.store.issue_plugin_token(
            user["id"],
            security._hash_cookie(token),
            auth_env=auth_env,
            external_uid=external_uid,
        )
        return JSONResponse(
            {
                "token": token,
                "user": user,
                "identities": security.store.get_user_identities(user["id"]),
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.delete("/api/v1/auth/plugin-token")
    async def delete_plugin_token(request: Request):
        security = request.app.state.owner_security
        user = security.current_user(request)
        if user is None:
            raise HTTPException(401, detail="Authentication required")
        security.store.revoke_plugin_token(user["id"])
        return {"revoked": True}

    @app.get("/api/v1/auth/session")
    async def session(request: Request):
        security = getattr(request.app.state, "owner_security", None)
        if security is None or not security.origin_allowed(request):
            return JSONResponse(
                {"authenticated": False, "csrf_token": None, "user": None},
                status_code=503 if security is None else 403,
            )
        user = security.current_user(request)
        authenticated = security.demo_access or user is not None
        payload: dict[str, object] = {
            "authenticated": authenticated,
            "csrf_token": security.csrf(request.cookies.get(COOKIE, ""))
            if authenticated
            else None,
            "user": user,
            "memo_agent_claim": security.store.get_memo_agent_claim(user["id"])
            if user
            else None,
        }
        if user is not None:
            payload["identities"] = security.store.get_user_identities(user["id"])
        return JSONResponse(
            payload,
            headers={"Cache-Control": "no-store"},
        )

    def _resolve_request_origin(request: Request, *, prefer_env: bool = False) -> str:
        if prefer_env:
            configured = os.environ.get("MEMO_VAULT_HANDOFF_ORIGIN", "").strip()
            if configured:
                parts = urlsplit(configured)
                if parts.scheme and parts.netloc:
                    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"
        origin_header = (request.headers.get("origin") or "").strip()
        if origin_header:
            parts = urlsplit(origin_header)
            if parts.scheme and parts.netloc:
                return f"{parts.scheme.lower()}://{parts.netloc.lower()}"
        return f"{request.url.scheme.lower()}://{request.url.netloc.lower()}"

    def _clear_previous_session_cookie(security: OwnerSecurity, request: Request) -> None:
        prev_cookie = request.cookies.get(COOKIE, "")
        if prev_cookie:
            security.store.delete_auth_session(security._hash_cookie(prev_cookie))

    @app.post("/api/v1/auth/handoff/exchange")
    async def exchange_handoff(body: HandoffExchangeRequest, request: Request):
        security = getattr(request.app.state, "owner_security", None)
        if security is None or not security.origin_allowed(request):
            return JSONResponse(
                {"detail": {"code": "ACCESS_DENIED", "message": "Access denied."}},
                status_code=403,
            )
        if not security._check_rate_limit(request):
            return JSONResponse(
                {"detail": {"code": "RATE_LIMITED", "message": "请求过于频繁，请稍后再试。"}},
                status_code=429,
            )
        exchange_url = os.environ.get("MEMO_VAULT_DATABE_HANDOFF_EXCHANGE_URL", "").strip()
        shared_secret = os.environ.get("MEMO_VAULT_DATABE_HANDOFF_SECRET", "").strip()
        if not exchange_url or not shared_secret:
            return JSONResponse(
                {
                    "detail": {
                        "code": "HANDOFF_NOT_CONFIGURED",
                        "message": "登录交接服务尚未配置，请使用网页账号密码或钱包签名登录。",
                    }
                },
                status_code=503,
            )
        target_origin = _resolve_request_origin(request, prefer_env=True)
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                upstream = await client.post(
                    exchange_url,
                    json={
                        "code": body.code.strip(),
                        "target_origin": target_origin,
                        "flow": body.flow.strip(),
                    },
                    headers={"X-Vault-Handoff-Secret": shared_secret},
                )
        except httpx.HTTPError:
            return JSONResponse(
                {
                    "detail": {
                        "code": "HANDOFF_UPSTREAM_UNAVAILABLE",
                        "message": "认证服务暂不可用，请稍后重试。",
                    }
                },
                status_code=503,
            )

        upstream_json = None
        try:
            upstream_json = upstream.json()
        except ValueError:
            upstream_json = None

        if upstream.status_code >= 400 or not isinstance(upstream_json, dict) or not upstream_json.get("success"):
            err_code = str(
                (upstream_json or {}).get("error_code")
                or "HANDOFF_EXCHANGE_FAILED"
            )
            err_msg = str(
                (upstream_json or {}).get("error")
                or "登录码无效或已过期，请从插件重新发起登录。"
            )
            status_map = {
                "HANDOFF_CODE_INVALID": 401,
                "HANDOFF_ORIGIN_MISMATCH": 403,
                "HANDOFF_CODE_USED": 409,
                "HANDOFF_CODE_EXPIRED": 410,
                "HANDOFF_NOT_CONFIGURED": 503,
            }
            resp_status = status_map.get(err_code, upstream.status_code if 400 <= upstream.status_code < 500 else 502)
            return JSONResponse(
                {"detail": {"code": err_code, "message": err_msg}},
                status_code=resp_status,
                headers={"Cache-Control": "no-store"},
            )

        data = upstream_json.get("data") if isinstance(upstream_json.get("data"), dict) else {}
        uid = str(data.get("uid", "")).strip()
        if not uid:
            return JSONResponse(
                {"detail": {"code": "HANDOFF_INVALID_IDENTITY", "message": "认证服务返回了空的账号标识。"}},
                status_code=502,
            )

        _clear_previous_session_cookie(security, request)
        try:
            user = security.store.resolve_or_create_external_user(
                auth_env=str(data.get("auth_env", "")),
                external_uid=uid,
                verified_wallet=str(data.get("verified_wallet", "")),
                verified_email=str(data.get("verified_email", "")),
                display_name=str(data.get("display_name", "")),
            )
        except IdentityConflictError as exc:
            return JSONResponse(
                {
                    "detail": {
                        "code": "IDENTITY_SPACE_CONFLICT",
                        "message": "已验证身份对应多个历史 Vault 空间，为保留原数据已暂停自动关联，请联系管理员核实。",
                        "user_ids": exc.user_ids,
                    }
                },
                status_code=409,
                headers={"Cache-Control": "no-store"},
            )
        security.store.touch_email_user_login(user["id"], get_utc_now().isoformat())
        return security.issue_session_response(request, user, status_code=200)

    @app.post("/api/v1/auth/wallet/challenge")
    async def wallet_challenge(body: WalletChallengeRequest, request: Request):
        security = getattr(request.app.state, "owner_security", None)
        if security is None or not security.origin_allowed(request):
            return JSONResponse(
                {"detail": {"code": "ACCESS_DENIED", "message": "Access denied."}},
                status_code=403,
            )
        if not security._check_rate_limit(request):
            return JSONResponse(
                {"detail": {"code": "RATE_LIMITED", "message": "请求过于频繁，请稍后再试。"}},
                status_code=429,
            )
        wallet_address = body.wallet_address.strip().lower()
        origin = _resolve_request_origin(request)
        nonce = secrets.token_hex(32)
        now_dt = get_utc_now()
        now_ts = now_dt.timestamp()
        ttl_seconds = 300
        expires_at = now_ts + ttl_seconds
        message = (
            "MEMO Vault Sign-In\n"
            f"Origin: {origin}\n"
            f"Wallet: {wallet_address}\n"
            f"Nonce: {nonce}\n"
            f"Issued At: {now_dt.isoformat()}\n"
            f"Expires In: {ttl_seconds}s"
        )
        security.store.create_wallet_challenge(
            nonce=nonce,
            wallet_address=wallet_address,
            origin=origin,
            message=message,
            expires_at=expires_at,
            created_at=now_dt.isoformat(),
            now_ts=now_ts,
        )
        return JSONResponse(
            {
                "nonce": nonce,
                "wallet_address": wallet_address,
                "origin": origin,
                "message": message,
                "expires_in": ttl_seconds,
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/v1/auth/wallet/verify")
    async def wallet_verify(body: WalletVerifyRequest, request: Request):
        security = getattr(request.app.state, "owner_security", None)
        if security is None or not security.origin_allowed(request):
            return JSONResponse(
                {"detail": {"code": "ACCESS_DENIED", "message": "Access denied."}},
                status_code=403,
            )
        if not security._check_rate_limit(request):
            return JSONResponse(
                {"detail": {"code": "RATE_LIMITED", "message": "请求过于频繁，请稍后再试。"}},
                status_code=429,
            )
        wallet_address = body.wallet_address.strip().lower()
        origin = _resolve_request_origin(request)
        now_ts = get_utc_now().timestamp()
        challenge = security.store.get_wallet_challenge(body.nonce)
        if challenge is None:
            return JSONResponse(
                {"detail": {"code": "WALLET_CHALLENGE_INVALID", "message": "签名挑战不存在或已失效，请重新发起签名。"}},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        if challenge["consumed_at"] is not None:
            return JSONResponse(
                {"detail": {"code": "WALLET_CHALLENGE_USED", "message": "该签名挑战已被使用，请重新发起签名。"}},
                status_code=409,
                headers={"Cache-Control": "no-store"},
            )
        if float(challenge["expires_at"]) <= now_ts:
            return JSONResponse(
                {"detail": {"code": "WALLET_CHALLENGE_EXPIRED", "message": "签名挑战已过期，请重新发起签名。"}},
                status_code=410,
                headers={"Cache-Control": "no-store"},
            )
        if str(challenge["wallet_address"]).lower() != wallet_address or str(challenge["origin"]) != origin:
            return JSONResponse(
                {"detail": {"code": "WALLET_CHALLENGE_MISMATCH", "message": "钱包地址或站点域名与签名挑战不匹配。"}},
                status_code=403,
                headers={"Cache-Control": "no-store"},
            )
        try:
            recovered = await verify_wallet_signature(str(challenge["message"]), body.signature)
        except WalletSignatureError:
            return JSONResponse(
                {"detail": {"code": "WALLET_SIGNATURE_INVALID", "message": "钱包签名验证失败。"}},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        if recovered.lower() != wallet_address:
            return JSONResponse(
                {"detail": {"code": "WALLET_SIGNATURE_INVALID", "message": "签名地址与所选钱包不一致。"}},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        if not security.store.consume_wallet_challenge(
            nonce=body.nonce,
            wallet_address=wallet_address,
            origin=origin,
            now_ts=now_ts,
        ):
            return JSONResponse(
                {"detail": {"code": "WALLET_CHALLENGE_USED", "message": "该签名挑战已被消费，请重新发起签名。"}},
                status_code=409,
                headers={"Cache-Control": "no-store"},
            )

        _clear_previous_session_cookie(security, request)
        try:
            user = security.store.resolve_or_create_external_user(
                verified_wallet=wallet_address,
            )
        except IdentityConflictError as exc:
            return JSONResponse(
                {
                    "detail": {
                        "code": "IDENTITY_SPACE_CONFLICT",
                        "message": "该钱包与已有账号存在空间归属冲突，已保留原数据并暂停自动关联，请联系管理员核实。",
                        "user_ids": exc.user_ids,
                    }
                },
                status_code=409,
                headers={"Cache-Control": "no-store"},
            )
        security.store.touch_email_user_login(user["id"], get_utc_now().isoformat())
        return security.issue_session_response(request, user, status_code=200)

    async def precheck_agent_id(
        body: AgentIdLookupRequest, request: Request
    ) -> tuple[OwnerSecurity, str, bool]:
        security = getattr(request.app.state, "owner_security", None)
        if security is None or not security.origin_allowed(request):
            raise HTTPException(403, detail="Access denied.")
        if not security._check_rate_limit(request):
            raise HTTPException(429, detail="请求过于频繁，请稍后再试。")
        label = body.name.strip().lower().removesuffix(".ai")
        if not re.fullmatch(r"[a-z0-9]{3,15}", label):
            raise HTTPException(422, detail="请输入 3–15 位字母或数字，可带 .ai 后缀。")
        name = f"{label}.ai"
        try:
            exists = await lookup_agent_id(name)
        except httpx.TimeoutException as exc:
            raise HTTPException(
                503, detail="Agent ID 查询连接超时，请检查 Vault 后端的网络或代理配置。"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(
                503, detail="Agent ID 查询暂不可用，请稍后重试。"
            ) from exc
        return security, name, exists

    @app.post("/api/v1/auth/agent-id/lookup")
    async def agent_id_lookup(body: AgentIdLookupRequest, request: Request):
        _, name, exists = await precheck_agent_id(body, request)
        return {"name": name, "exists": exists}

    def _normalize_vault_agent_id(raw_name: str) -> str:
        label = raw_name.strip().lower().removesuffix(".ai")
        if not re.fullmatch(r"[a-z0-9_-]{3,32}", label):
            raise HTTPException(
                422, detail="请输入有效的 Agent ID（3–32 位字母、数字、下划线或连字符，默认后缀 .ai）。"
            )
        return f"{label}.ai"

    @app.post("/api/v1/auth/agent-id/check")
    async def agent_id_check(body: AgentIdLookupRequest, request: Request):
        security = getattr(request.app.state, "owner_security", None)
        if security is None or not security.origin_allowed(request):
            raise HTTPException(403, detail="Access denied")
        if not security._check_rate_limit(request):
            raise HTTPException(429, detail="请求过于频繁，请稍后再试。")
        name = _normalize_vault_agent_id(body.name)
        user = security.store.get_email_user_by_email(name)
        return {"name": name, "registered": user is not None}

    @app.post("/api/v1/auth/agent-id/quick-register", status_code=201)
    async def agent_id_quick_register(body: AgentIdRegistrationRequest, request: Request):
        security = getattr(request.app.state, "owner_security", None)
        if security is None or not security.origin_allowed(request):
            raise HTTPException(403, detail="Access denied")
        if not security._check_rate_limit(request):
            raise HTTPException(429, detail="请求过于频繁，请稍后再试。")
        name = _normalize_vault_agent_id(body.name)
        try:
            user = security.store.create_email_user(
                email=name,
                password_hash=hash_password(body.password),
                display_name=name,
                created_at=get_utc_now().isoformat(),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(
                409, detail="该 Agent ID 已注册，请直接输入密码登录。"
            ) from exc
        return security.issue_session_response(request, user, status_code=201)

    @app.post("/api/v1/auth/agent-id/register", status_code=201)
    async def agent_id_register(body: AgentIdRegistrationRequest, request: Request):
        security, name, exists = await precheck_agent_id(body, request)
        if not exists:
            raise HTTPException(422, detail="未查到有效的 Agent ID 记录。")
        registration_id = security.store.create_agent_id_registration(
            agent_id=name,
            password_hash=hash_password(body.password),
            created_at=get_utc_now().isoformat(),
        )
        return {
            "registration_id": registration_id,
            "name": name,
            "status": "pending_payment",
        }

    def registration_credentials(body, request):
        security = getattr(request.app.state, "owner_security", None)
        if security is None or not security.origin_allowed(request):
            raise HTTPException(403, detail="Access denied")
        if not security._check_rate_limit(request):
            raise HTTPException(429, detail="请求过于频繁")
        registration = security.store.get_agent_registration(body.registration_id)
        if registration is None or not verify_password(
            body.password, registration["password_hash"]
        ):
            raise HTTPException(401, detail="申请编号或密码错误")
        if not contract_payment.enabled():
            raise HTTPException(503, detail="合约付款尚未配置")
        return security, registration

    async def check_name_payer(registration, payer):
        proxy = os.environ.get("MEMO_VAULT_LOOKUP_PROXY", "").strip() or None
        async with httpx.AsyncClient(timeout=5, proxy=proxy) as client:
            response = await client.get(
                "https://nameapi.space.id/getAddress",
                params={"domain": registration["agent_id"]},
            )
            response.raise_for_status()
            address = response.json().get("address", "")
            if address.lower() != payer.lower():
                raise HTTPException(
                    403, detail="付款钱包与 Agent ID 名称所属地址不一致"
                )

    @app.post("/api/v1/auth/agent-id/payment")
    async def registration_payment(body: RegistrationPaymentRequest, request: Request):
        security, registration = registration_credentials(body, request)
        try:
            await check_name_payer(registration, body.payer_address)
            if security.store.agent_registration_conflicts(
                registration["id"], registration["agent_id"], body.payer_address
            ):
                raise HTTPException(409, detail="此名称或钱包已注册，请直接登录")
            saved = security.store.get_registration_payment(registration["id"])
            if saved and saved["user_id"]:
                raise HTTPException(409, detail="注册已付款，请登录并查询原领取记录")
            previous = json.loads(saved["quotation"]) if saved else None
            if saved is None or (
                not saved["user_id"] and previous["order"]["deadline"] < time.time()
            ):
                if saved and saved["payer"] != body.payer_address.lower():
                    raise HTTPException(409, detail="申请已绑定其他付款钱包")
                quotation = await contract_payment.quote(
                    "registration", body.payer_address, previous=previous
                )
                saved = security.store.bind_registration_payment(
                    registration, quotation
                )
            if saved["payer"] != body.payer_address.lower():
                raise HTTPException(409, detail="申请已绑定其他付款钱包")
            return {
                "registration_id": registration["id"],
                "payment": json.loads(saved["quotation"]),
            }
        except (ValueError, KeyError, httpx.HTTPError, TimeoutError) as exc:
            raise HTTPException(503, detail="注册付款报价暂不可用") from exc

    @app.post("/api/v1/auth/agent-id/complete")
    async def registration_complete(
        body: RegistrationCompleteRequest, request: Request
    ):
        security, registration = registration_credentials(body, request)
        saved = security.store.get_registration_payment(registration["id"])
        if saved is None or saved["payer"] != body.payer_address.lower():
            raise HTTPException(409, detail="请先获取绑定钱包的注册账单")
        try:
            await check_name_payer(registration, body.payer_address)
            await contract_payment.verify(json.loads(saved["quotation"]), body.tx_hash)
            user = security.store.activate_agent_registration(
                registration, body.tx_hash
            )
        except (
            ValueError,
            KeyError,
            sqlite3.IntegrityError,
            httpx.HTTPError,
            TimeoutError,
        ) as exc:
            raise HTTPException(409, detail="注册收据未通过核验或身份已被绑定") from exc
        return security.issue_session_response(request, user, status_code=200)

    @app.post("/api/v1/auth/register")
    async def register(body: EmailAuthRequest, request: Request):
        security = getattr(request.app.state, "owner_security", None)
        if security is None or not security.origin_allowed(request):
            return JSONResponse(
                {"detail": {"code": "ACCESS_DENIED", "message": "Access denied."}},
                status_code=403,
            )
        if not security._check_rate_limit(request):
            return JSONResponse(
                {
                    "detail": {
                        "code": "RATE_LIMITED",
                        "message": "请求过于频繁，请稍后再试。",
                    }
                },
                status_code=429,
            )
        email = normalize_email(body.email)
        if email is None:
            return JSONResponse(
                {
                    "detail": {
                        "code": "INVALID_EMAIL",
                        "message": "请输入有效的邮箱地址。",
                    }
                },
                status_code=422,
            )
        display_name = email.split("@", 1)[0][:64]
        try:
            user = security.store.create_email_user(
                email=email,
                password_hash=hash_password(body.password),
                display_name=display_name,
                created_at=get_utc_now().isoformat(),
            )
        except sqlite3.IntegrityError:
            return JSONResponse(
                {
                    "detail": {
                        "code": "EMAIL_ALREADY_REGISTERED",
                        "message": "该邮箱已注册，请直接登录。",
                    }
                },
                status_code=409,
            )
        return security.issue_session_response(request, user, status_code=201)

    @app.post("/api/v1/auth/login")
    async def login(body: EmailAuthRequest, request: Request):
        security = getattr(request.app.state, "owner_security", None)
        if security is None or not security.origin_allowed(request):
            return JSONResponse(
                {"detail": {"code": "ACCESS_DENIED", "message": "Access denied."}},
                status_code=403,
            )
        if not security._check_rate_limit(request):
            return JSONResponse(
                {
                    "detail": {
                        "code": "RATE_LIMITED",
                        "message": "请求过于频繁，请稍后再试。",
                    }
                },
                status_code=429,
            )
        email = normalize_email(body.email)
        if re.fullmatch(r"[a-z0-9_-]{3,32}(?:[.]ai)?", body.email.strip().lower()):
            email = body.email.strip().lower().removesuffix(".ai") + ".ai"
        if email is None:
            return JSONResponse(
                {
                    "detail": {
                        "code": "INVALID_CREDENTIALS",
                        "message": "账号或密码错误。",
                    }
                },
                status_code=401,
            )
        user_row = security.store.get_email_user_by_email(email)
        if user_row is None or not verify_password(
            body.password, user_row["password_hash"]
        ):
            return JSONResponse(
                {
                    "detail": {
                        "code": "INVALID_CREDENTIALS",
                        "message": "账号或密码错误。",
                    }
                },
                status_code=401,
            )
        security.store.touch_email_user_login(user_row["id"], get_utc_now().isoformat())
        user = {
            "id": user_row["id"],
            "email": user_row["email"],
            "display_name": user_row["display_name"],
        }
        return security.issue_session_response(request, user, status_code=200)

    @app.post("/api/v1/auth/logout")
    async def logout(request: Request):
        security = getattr(request.app.state, "owner_security", None)
        if security is None or not security.origin_allowed(request):
            return JSONResponse(
                {"detail": {"code": "ACCESS_DENIED", "message": "Access denied."}},
                status_code=403,
            )
        cookie = request.cookies.get(COOKIE, "")
        if cookie:
            if not hmac.compare_digest(
                request.headers.get("x-vault-csrf", ""),
                security.csrf(cookie),
            ):
                return JSONResponse(
                    {
                        "detail": {
                            "code": "CSRF_REQUIRED",
                            "message": "Invalid CSRF token.",
                        }
                    },
                    status_code=403,
                )
            security.store.delete_auth_session(security._hash_cookie(cookie))
        response = JSONResponse(
            {"authenticated": False, "csrf_token": None, "user": None},
            headers={"Cache-Control": "no-store"},
        )
        response.delete_cookie(COOKIE)
        return response
