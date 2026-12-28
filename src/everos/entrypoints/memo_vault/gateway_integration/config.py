"""Gateway 私有接入适配层的环境变量配置解析。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass

VALID_ENVIRONMENTS = frozenset({"local", "did-testnet", "mainnet"})


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(raw: str | None, default: int) -> int:
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


@dataclass(frozen=True, slots=True)
class GatewayIntegrationConfig:
    """Gateway 接入运行配置（按环境与链严格隔离）。"""

    enabled: bool = False
    environment: str = "did-testnet"
    chain_id: int = 97
    service_version: str = "0.2.0"
    catalog_revision: int = 1
    gateway_internal_base: str = ""
    jwks_url: str = ""
    jwks_static_json: str = ""
    issuer: str = ""
    audience: str = "vault-private"
    clock_skew_seconds: int = 30
    max_jwt_ttl_seconds: int = 300
    jwks_cache_ttl_seconds: int = 300
    jwks_refresh_cooldown_seconds: int = 10
    identity_issuer: str = ""
    service_client_id: str = ""
    service_private_key_path: str = ""
    gateway_integration_resource: str = ""
    direct_public_access_disabled: bool = False

    def resolved_jwks_url(self) -> str:
        if self.jwks_url:
            return self.jwks_url
        if self.gateway_internal_base:
            return f"{self.gateway_internal_base.rstrip('/')}/v1/integrations/jwks"
        return ""

    def parsed_static_jwks(self) -> dict[str, object] | None:
        if not self.jwks_static_json.strip():
            return None
        parsed = json.loads(self.jwks_static_json)
        if not isinstance(parsed, dict):
            raise ValueError("MEMO_VAULT_GATEWAY_JWKS_JSON must be a JSON object")
        return parsed


def load_gateway_config() -> GatewayIntegrationConfig:
    """从当前进程环境变量加载 Gateway 接入配置。"""
    environment = (
        os.environ.get("MEMO_VAULT_GATEWAY_ENV", "did-testnet").strip() or "did-testnet"
    )
    if environment not in VALID_ENVIRONMENTS:
        raise ValueError(
            f"Invalid MEMO_VAULT_GATEWAY_ENV={environment!r}; expected one of {sorted(VALID_ENVIRONMENTS)}"
        )

    return GatewayIntegrationConfig(
        enabled=_parse_bool(os.environ.get("MEMO_VAULT_GATEWAY_ENABLED"), False),
        environment=environment,
        chain_id=_parse_int(os.environ.get("MEMO_VAULT_GATEWAY_CHAIN_ID"), 97),
        service_version=(
            os.environ.get("MEMO_VAULT_GATEWAY_SERVICE_VERSION", "0.2.0").strip()
            or "0.2.0"
        ),
        catalog_revision=_parse_int(
            os.environ.get("MEMO_VAULT_GATEWAY_CATALOG_REVISION"), 1
        ),
        gateway_internal_base=os.environ.get(
            "MEMO_VAULT_GATEWAY_INTERNAL_BASE", ""
        ).strip(),
        jwks_url=os.environ.get("MEMO_VAULT_GATEWAY_JWKS_URL", "").strip(),
        jwks_static_json=os.environ.get("MEMO_VAULT_GATEWAY_JWKS_JSON", "").strip(),
        issuer=os.environ.get("MEMO_VAULT_GATEWAY_ISSUER", "").strip(),
        audience=(
            os.environ.get("MEMO_VAULT_GATEWAY_AUDIENCE", "vault-private").strip()
            or "vault-private"
        ),
        clock_skew_seconds=max(
            0, _parse_int(os.environ.get("MEMO_VAULT_GATEWAY_CLOCK_SKEW_SECONDS"), 30)
        ),
        max_jwt_ttl_seconds=max(
            1, _parse_int(os.environ.get("MEMO_VAULT_GATEWAY_MAX_TTL_SECONDS"), 300)
        ),
        jwks_cache_ttl_seconds=max(
            10,
            _parse_int(
                os.environ.get("MEMO_VAULT_GATEWAY_JWKS_CACHE_TTL_SECONDS"), 300
            ),
        ),
        jwks_refresh_cooldown_seconds=max(
            1,
            _parse_int(
                os.environ.get("MEMO_VAULT_GATEWAY_JWKS_REFRESH_COOLDOWN_SECONDS"), 10
            ),
        ),
        identity_issuer=os.environ.get("MEMO_VAULT_IDENTITY_ISSUER", "").strip(),
        service_client_id=os.environ.get("MEMO_VAULT_SERVICE_CLIENT_ID", "").strip(),
        service_private_key_path=os.environ.get(
            "MEMO_VAULT_SERVICE_PRIVATE_KEY_PATH", ""
        ).strip(),
        gateway_integration_resource=os.environ.get(
            "MEMO_VAULT_GATEWAY_INTEGRATION_RESOURCE", ""
        ).strip(),
        direct_public_access_disabled=_parse_bool(
            os.environ.get("MEMO_VAULT_DIRECT_PUBLIC_ACCESS_DISABLED"), False
        ),
    )
