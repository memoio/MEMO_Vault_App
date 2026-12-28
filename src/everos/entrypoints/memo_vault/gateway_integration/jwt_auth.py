"""Gateway 委托 JWT（RS256）验签、JWKS 缓存与 JTI 防重放认证器。"""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode

import httpx
import jwt
from fastapi import Request
from jwt.algorithms import RSAAlgorithm
from pydantic import ValidationError

from .canonical import sha256_hex
from .config import GatewayIntegrationConfig
from .schemas import DelegationClaims, GatewayContractError
from .store import GatewayIntegrationStore


def normalize_request_path(request: Request) -> str:
    """规范化请求路径与 query，与委托 JWT 中的 path 字段精确比对。"""
    path = request.url.path
    raw_query = request.url.query
    if not raw_query:
        return path
    pairs = sorted(parse_qsl(raw_query, keep_blank_values=True))
    return f"{path}?{urlencode(pairs, doseq=True)}"


class JwksKeyProvider:
    """按 kid 缓存 Gateway 公钥，支持未知 kid 限流刷新及测试静态注入。"""

    def __init__(self, config: GatewayIntegrationConfig) -> None:
        self.config = config
        self._keys: dict[str, Any] = {}
        self._loaded_at: float = 0.0
        self._last_refresh_attempt: float = 0.0

    def _load_keys_from_dict(self, jwks: dict[str, Any]) -> dict[str, Any]:
        raw_keys = jwks.get("keys")
        if not isinstance(raw_keys, list):
            raise ValueError("JWKS response missing 'keys' list")
        parsed: dict[str, Any] = {}
        for item in raw_keys:
            if not isinstance(item, dict):
                continue
            if item.get("kty") != "RSA":
                continue
            alg = item.get("alg")
            if alg is not None and alg != "RS256":
                continue
            kid = item.get("kid")
            if not isinstance(kid, str) or not kid.strip():
                continue
            parsed[kid] = RSAAlgorithm.from_jwk(json.dumps(item))
        return parsed

    async def _refresh(self, *, force: bool = False) -> None:
        now = time.monotonic()
        static_jwks = self.config.parsed_static_jwks()
        if static_jwks is not None:
            self._keys = self._load_keys_from_dict(static_jwks)
            self._loaded_at = now
            return

        if (
            force
            and (now - self._last_refresh_attempt)
            < self.config.jwks_refresh_cooldown_seconds
        ):
            return

        jwks_url = self.config.resolved_jwks_url()
        if not jwks_url:
            raise GatewayContractError(
                status_code=503,
                code="UPSTREAM_UNAVAILABLE",
                message="Gateway JWKS endpoint is not configured.",
                retryable=True,
            )

        self._last_refresh_attempt = now
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(jwks_url)
                resp.raise_for_status()
                jwks = resp.json()
        except Exception as exc:
            raise GatewayContractError(
                status_code=503,
                code="UPSTREAM_UNAVAILABLE",
                message="Failed to fetch Gateway JWKS.",
                retryable=True,
            ) from exc

        self._keys = self._load_keys_from_dict(jwks)
        self._loaded_at = now

    async def get_public_key(self, kid: str) -> Any:
        now = time.monotonic()
        cache_expired = (
            not self._keys
            or (now - self._loaded_at) >= self.config.jwks_cache_ttl_seconds
        )
        if cache_expired:
            await self._refresh(force=False)
        key = self._keys.get(kid)
        if key is None:
            await self._refresh(force=True)
            key = self._keys.get(kid)
        return key


class GatewayAuthenticator:
    """校验 Gateway → Vault 私有接口的 RS256 委托 JWT 及请求绑定。"""

    def __init__(
        self,
        config: GatewayIntegrationConfig,
        store: GatewayIntegrationStore,
        key_provider: JwksKeyProvider | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.key_provider = key_provider or JwksKeyProvider(config)

    async def verify_request(
        self,
        request: Request,
        *,
        allowed_phases: set[str],
        raw_body: bytes,
        require_contract_header: bool = True,
        require_request_id_header: bool = True,
        consume_jti: bool = True,
    ) -> DelegationClaims:
        req_id_hdr = (request.headers.get("x-request-id") or "").strip()

        if require_contract_header:
            ver_hdr = (request.headers.get("x-memo-contract-version") or "").strip()
            if ver_hdr != "1":
                raise GatewayContractError(
                    status_code=422,
                    code="UNSUPPORTED_CONTRACT_VERSION",
                    message="X-Memo-Contract-Version header must be '1'.",
                    request_id=req_id_hdr or None,
                )

        auth_header = (request.headers.get("authorization") or "").strip()
        if not auth_header.startswith("Bearer "):
            raise GatewayContractError(
                status_code=401,
                code="UNAUTHENTICATED",
                message="Missing Gateway delegation bearer token.",
                request_id=req_id_hdr or None,
            )
        token = auth_header[7:].strip()
        if not token:
            raise GatewayContractError(
                status_code=401,
                code="UNAUTHENTICATED",
                message="Empty Gateway delegation bearer token.",
                request_id=req_id_hdr or None,
            )

        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise GatewayContractError(
                status_code=401,
                code="UNAUTHENTICATED",
                message="Malformed delegation JWT header.",
                request_id=req_id_hdr or None,
            ) from exc

        if header.get("alg") != "RS256":
            raise GatewayContractError(
                status_code=401,
                code="UNAUTHENTICATED",
                message="Only RS256 delegation tokens are accepted.",
                request_id=req_id_hdr or None,
            )
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid.strip():
            raise GatewayContractError(
                status_code=401,
                code="UNAUTHENTICATED",
                message="Delegation JWT is missing key id (kid).",
                request_id=req_id_hdr or None,
            )

        public_key = await self.key_provider.get_public_key(kid)
        if public_key is None:
            raise GatewayContractError(
                status_code=401,
                code="UNAUTHENTICATED",
                message="Unknown delegation signing key.",
                request_id=req_id_hdr or None,
            )

        decode_kwargs: dict[str, Any] = {
            "algorithms": ["RS256"],
            "audience": self.config.audience,
            "leeway": self.config.clock_skew_seconds,
            "options": {
                "require": ["iss", "aud", "iat", "exp", "jti"],
                "verify_signature": True,
                "verify_exp": True,
                "verify_iat": True,
                "verify_aud": True,
                "verify_iss": bool(self.config.issuer),
            },
        }
        if self.config.issuer:
            decode_kwargs["issuer"] = self.config.issuer

        try:
            raw_claims = jwt.decode(token, public_key, **decode_kwargs)
        except jwt.ExpiredSignatureError as exc:
            raise GatewayContractError(
                status_code=401,
                code="UNAUTHENTICATED",
                message="Delegation token has expired.",
                request_id=req_id_hdr or None,
            ) from exc
        except jwt.PyJWTError as exc:
            raise GatewayContractError(
                status_code=401,
                code="UNAUTHENTICATED",
                message="Invalid delegation token signature or claims.",
                request_id=req_id_hdr or None,
            ) from exc

        try:
            claims = DelegationClaims.model_validate(raw_claims)
        except ValidationError as exc:
            raise GatewayContractError(
                status_code=401,
                code="UNAUTHENTICATED",
                message="Delegation token claims failed schema validation.",
                request_id=req_id_hdr or None,
            ) from exc

        # 有效期上限校验（契约约定 <= 300 秒）
        if (
            claims.exp < claims.iat
            or (claims.exp - claims.iat) > self.config.max_jwt_ttl_seconds
        ):
            raise GatewayContractError(
                status_code=401,
                code="UNAUTHENTICATED",
                message="Delegation token lifetime exceeds allowed maximum.",
                request_id=claims.request_id,
            )

        # 严格环境与链隔离（满足 T14：禁止跨环境/跨链混用）
        if (
            claims.environment != self.config.environment
            or claims.chain_id != self.config.chain_id
        ):
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Delegation token environment or chain_id does not match this Vault deployment.",
                request_id=claims.request_id,
            )

        # Phase 校验
        if claims.phase not in allowed_phases:
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message=f"Delegation phase '{claims.phase}' is not allowed for this endpoint.",
                request_id=claims.request_id,
            )

        # 请求头 X-Request-ID 校验
        if require_request_id_header:
            if not req_id_hdr or req_id_hdr != claims.request_id:
                raise GatewayContractError(
                    status_code=422,
                    code="INVALID_ARGUMENTS",
                    message="X-Request-ID header must match delegation request_id.",
                    request_id=claims.request_id,
                )

        # HTTP Method / Path / Body SHA-256 绑定校验
        if claims.method.upper() != request.method.upper():
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Delegation token HTTP method mismatch.",
                request_id=claims.request_id,
            )
        actual_path = normalize_request_path(request)
        if claims.path != actual_path and claims.path != request.url.path:
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Delegation token request path mismatch.",
                request_id=claims.request_id,
            )
        if raw_body:
            expected_hash = sha256_hex(raw_body)
            if claims.body_sha256 != expected_hash:
                raise GatewayContractError(
                    status_code=403,
                    code="PERMISSION_DENIED",
                    message="Delegation token body_sha256 mismatch.",
                    request_id=claims.request_id,
                )
        elif claims.body_sha256 is not None:
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Delegation token expects a non-empty request body.",
                request_id=claims.request_id,
            )

        # JTI 防重放校验
        if consume_jti:
            now_ts = int(time.time())
            if not self.store.consume_jti(claims.jti, claims.exp, now_ts):
                raise GatewayContractError(
                    status_code=401,
                    code="UNAUTHENTICATED",
                    message="Delegation token jti has already been used.",
                    request_id=claims.request_id,
                )

        return claims
