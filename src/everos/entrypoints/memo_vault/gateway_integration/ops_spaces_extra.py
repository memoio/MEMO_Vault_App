"""多 Agent 空间解绑/换绑、隔离断言与 T04 直连收口守卫。

本模块只负责增量能力，不修改现有 dispatcher/app 集成点：
- rebind_or_unlink_space_agent：带乐观锁与跨账号校验的空间 Agent 换绑/解绑；
- assert_agent_space_access：Agent 绑定 + 项目/Grant 范围双层隔离断言；
- DirectAccessGuard：由 MEMO_VAULT_ENFORCE_GATEWAY_ONLY 控制的直连拦截守卫。
"""

from __future__ import annotations

import json
import os
import posixpath
import sqlite3
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, urlsplit

from .canonical import utc_now_rfc3339
from .schemas import DelegationClaims, GatewayContractError
from .store import GatewayIntegrationStore

ENFORCE_GATEWAY_ONLY_ENV = "MEMO_VAULT_ENFORCE_GATEWAY_ONLY"
DIRECT_ACCESS_DISABLED_CODE = "DIRECT_ACCESS_DISABLED_USE_GATEWAY"

GATEWAY_API_PREFIX = "/api/v1/integrations/gateway"
ALLOWED_HEALTH_PATHS = frozenset({"/health", "/healthz"})
# 历史账号本人登录态审批端点必须可在直连收口开启时完成身份确认。
ALLOWED_ACCOUNT_LINK_AUTH_PATHS = frozenset({"/api/v1/auth/account-link/approve"})
# 显式列出的直连私有业务路径前缀（enforce=True 时全部拦截）。
DIRECT_BLOCKED_PREFIXES = (
    "/api/v1/plugin",
    "/api/v1/memories",
    "/api/v1/projects",
    "/api/v1/mcp",
    "/api/v1/files",
    "/api/v1/agent-chat",
)

_SPACE_EXTRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS gateway_space_agent_audit_events (
    event_id TEXT PRIMARY KEY,
    environment TEXT NOT NULL,
    space_id TEXT NOT NULL,
    owner_memo_did TEXT NOT NULL,
    gateway_account_id TEXT,
    event_type TEXT NOT NULL,
    previous_agent_did TEXT,
    new_agent_did TEXT,
    previous_revision INTEGER NOT NULL,
    new_revision INTEGER NOT NULL,
    actor_memo_did TEXT,
    actor_agent_did TEXT,
    request_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_gateway_space_agent_audit_space
    ON gateway_space_agent_audit_events(space_id, created_at DESC);
"""


def ensure_space_extra_tables(conn: sqlite3.Connection) -> None:
    """在根库增量创建空间 Agent 换绑/解绑审计事件表（幂等）。"""
    for statement in _SPACE_EXTRA_SCHEMA.split(";"):
        stmt = statement.strip()
        if stmt:
            conn.execute(stmt)


# --- 身份与租户辅助函数 ---


def _caller_owner_did(claims: DelegationClaims) -> str | None:
    if claims.memo_did and not claims.memo_did.startswith("did:memo:account:"):
        return claims.memo_did
    if claims.account_id:
        return f"did:memo:account:{claims.account_id}"
    if claims.owner_memo_did:
        return claims.owner_memo_did
    return claims.memo_did


def _claims_match_owner(space_owner_did: str, claims: DelegationClaims) -> bool:
    if claims.memo_did and claims.memo_did == space_owner_did:
        return True
    if claims.owner_memo_did and claims.owner_memo_did == space_owner_did:
        return True
    if (
        claims.account_id
        and space_owner_did == f"did:memo:account:{claims.account_id}"
    ):
        return True
    return False


def _gateway_account_id(claims: DelegationClaims) -> str | None:
    if claims.account_id:
        return str(claims.account_id)
    if claims.memo_did:
        return str(claims.memo_did)
    if claims.owner_memo_did:
        return str(claims.owner_memo_did)
    return None


def _tenant_db_path_for_space(
    store: GatewayIntegrationStore, space: dict[str, Any]
) -> Any:
    namespace = space.get("_namespace")
    root_store = store.root_store
    if not namespace or str(namespace) == "legacy":
        return root_store.database_path
    return root_store.data_dir / "users" / str(namespace) / "vault.sqlite3"


def _parse_expires_at(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        text = str(raw).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _valid_grant_project_ids(
    store: GatewayIntegrationStore,
    space: dict[str, Any],
    claims: DelegationClaims,
) -> set[str]:
    """读取租户库中未撤销/未过期且属于当前空间的有效 Grant 项目范围。"""
    path = _tenant_db_path_for_space(store, space)
    if not path.is_file():
        return set()
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "export_grants" not in tables:
            return set()
        rows = conn.execute(
            """SELECT id, config_json, expires_at, revoked, consumed
               FROM export_grants"""
        ).fetchall()
        meta_by_grant: dict[str, sqlite3.Row] = {}
        if "gateway_grant_meta" in tables:
            for meta in conn.execute(
                """SELECT grant_id, space_id, subject_type, subject_did
                   FROM gateway_grant_meta"""
            ).fetchall():
                meta_by_grant[str(meta["grant_id"])] = meta
    finally:
        conn.close()

    now_dt = datetime.now(UTC)
    space_id = str(space.get("space_id", ""))
    allowed: set[str] = set()
    for row in rows:
        if bool(row["revoked"]) or bool(row["consumed"]):
            continue
        expires_dt = _parse_expires_at(row["expires_at"])
        if expires_dt is None or expires_dt <= now_dt:
            continue
        try:
            config = json.loads(str(row["config_json"] or "{}"))
        except (TypeError, ValueError):
            continue
        if not isinstance(config, dict):
            continue
        project_ids = config.get("project_ids") or []
        if not isinstance(project_ids, list):
            continue
        meta = meta_by_grant.get(str(row["id"]))
        if meta is not None:
            if str(meta["space_id"]) != space_id:
                continue
            if claims.agent_did is not None:
                if (
                    str(meta["subject_type"]) != "agent"
                    or str(meta["subject_did"] or "") != claims.agent_did
                ):
                    continue
        allowed.update(str(pid) for pid in project_ids if pid)
    return allowed


def _deny_cross_space(request_id: str, message: str) -> GatewayContractError:
    return GatewayContractError(
        status_code=403,
        code="CROSS_SPACE_DENIED",
        message=message,
        request_id=request_id,
    )


# --- 空间 Agent 解绑 / 换绑 ---


def rebind_or_unlink_space_agent(
    store: GatewayIntegrationStore,
    claims: DelegationClaims,
    space_id: str,
    *,
    new_agent_did: str | None,
    expected_revision: int,
) -> dict[str, Any]:
    """解绑（new_agent_did=None）或换绑空间 Agent，完整保留空间历史业务数据。"""
    environment = claims.environment
    space = store.get_space(environment, space_id)
    if space is None:
        raise GatewayContractError(
            status_code=404,
            code="SPACE_NOT_FOUND",
            message="Memory space not found.",
            request_id=claims.request_id,
        )

    if claims.actor_type not in {"memo", "app"}:
        raise GatewayContractError(
            status_code=403,
            code="FORBIDDEN_SPACE",
            message="Only the space owner account can rebind or unlink an agent.",
            request_id=claims.request_id,
        )
    if not _claims_match_owner(str(space["owner_memo_did"]), claims):
        raise GatewayContractError(
            status_code=403,
            code="FORBIDDEN_SPACE",
            message="Not authorized to modify this memory space.",
            request_id=claims.request_id,
        )

    if not isinstance(expected_revision, int) or isinstance(expected_revision, bool):
        raise GatewayContractError(
            status_code=422,
            code="INVALID_ARGUMENTS",
            message="expected_revision must be an integer.",
            request_id=claims.request_id,
        )
    current_revision = int(space["revision"])
    if expected_revision != current_revision:
        raise GatewayContractError(
            status_code=409,
            code="REVISION_CONFLICT",
            message="Space revision does not match current version.",
            request_id=claims.request_id,
        )

    if new_agent_did is not None:
        if (
            not isinstance(new_agent_did, str)
            or not new_agent_did.startswith("did:memo:")
            or len(new_agent_did) > 256
        ):
            raise GatewayContractError(
                status_code=422,
                code="INVALID_AGENT_DID",
                message="new_agent_did must be a valid did:memo identifier.",
                request_id=claims.request_id,
            )
        elif new_agent_did == space["agent_did"]:
            pass
        occupied = store.list_spaces(
            environment=environment,
            owner_memo_did=str(space["owner_memo_did"]),
            agent_did=new_agent_did,
            status="active",
        )
        for other in occupied:
            if str(other["space_id"]) != str(space["space_id"]):
                raise GatewayContractError(
                    status_code=409,
                    code="AGENT_SPACE_CONFLICT",
                    message="Target agent_did is already bound to another active space.",
                    request_id=claims.request_id,
                )

    previous_agent_did = (
        str(space["agent_did"]) if space["agent_did"] is not None else None
    )
    updated = store.update_space(
        environment=environment,
        space_id=space_id,
        expected_revision=expected_revision,
        updates={"agent_did": new_agent_did},
    )
    if updated is None:
        raise GatewayContractError(
            status_code=409,
            code="REVISION_CONFLICT",
            message="Space revision does not match current version.",
            request_id=claims.request_id,
        )

    action = "unlinked" if new_agent_did is None else "rebound"
    event_type = "agent_unlinked" if new_agent_did is None else "agent_rebound"
    event_id = f"aspaudit_{uuid.uuid4().hex}"
    now_iso = utc_now_rfc3339()
    with store.root_store.connect() as db:
        ensure_space_extra_tables(db)
        db.execute(
            """INSERT INTO gateway_space_agent_audit_events
               (event_id, environment, space_id, owner_memo_did,
                gateway_account_id, event_type, previous_agent_did, new_agent_did,
                previous_revision, new_revision, actor_memo_did, actor_agent_did,
                request_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                event_id,
                environment,
                str(updated["space_id"]),
                str(updated["owner_memo_did"]),
                _gateway_account_id(claims),
                event_type,
                previous_agent_did,
                new_agent_did,
                current_revision,
                int(updated["revision"]),
                claims.memo_did,
                claims.agent_did,
                claims.request_id,
                now_iso,
            ),
        )

    revoked_previous_agent_did = (
        previous_agent_did
        if previous_agent_did is not None and previous_agent_did != new_agent_did
        else None
    )
    return {
        "action": action,
        "space_id": str(updated["space_id"]),
        "owner_memo_did": str(updated["owner_memo_did"]),
        "client_space_key": str(updated["client_space_key"]),
        "platform": str(updated["platform"]),
        "display_name": str(updated["display_name"]),
        "description": str(updated["description"]),
        "agent_did": updated["agent_did"],
        "previous_agent_did": previous_agent_did,
        "revoked_previous_agent_did": revoked_previous_agent_did,
        "project_ids": list(updated["project_ids"]),
        "revision": int(updated["revision"]),
        "status": str(updated["status"]),
        "audit_event_id": event_id,
        "audit_event_type": event_type,
        "created_at": str(updated["created_at"]),
        "updated_at": str(updated["updated_at"]),
    }


# --- 双层隔离断言 ---


def assert_agent_space_access(
    store: GatewayIntegrationStore,
    claims: DelegationClaims,
    space_id: str,
    project_id: str | None = None,
) -> dict[str, Any]:
    """校验 Agent 绑定、账号归属与项目/Grant 范围，越权立即 403 且零计费。"""
    space = store.get_space(claims.environment, space_id)
    if space is None:
        raise GatewayContractError(
            status_code=404,
            code="SPACE_NOT_FOUND",
            message="Memory space not found.",
            request_id=claims.request_id,
        )
    if (
        str(space.get("status") or "active") != "active"
        and (
            str(space.get("platform") or "") == "memo_vault_legacy"
            or str(space.get("client_space_key") or "").startswith("legacy:")
        )
    ):
        raise GatewayContractError(
            status_code=403,
            code="ACCOUNT_LINK_REVOKED",
            message="Memory space is archived because its account link was revoked.",
            request_id=claims.request_id,
        )

    owner_did = str(space["owner_memo_did"])
    if claims.actor_type == "agent":
        if not claims.agent_did:
            raise _deny_cross_space(
                claims.request_id, "Agent actor requires agent_did."
            )
        bound_agent = space["agent_did"]
        if not bound_agent or str(bound_agent) != claims.agent_did:
            raise _deny_cross_space(
                claims.request_id,
                "Agent is not bound to this memory space or binding changed.",
            )
        if not _claims_match_owner(owner_did, claims):
            raise _deny_cross_space(
                claims.request_id,
                "Agent is not authorized to access another account's space.",
            )
    elif claims.actor_type in {"memo", "app"}:
        if not _claims_match_owner(owner_did, claims):
            raise _deny_cross_space(
                claims.request_id,
                "Caller is not authorized to access another account's space.",
            )
    else:
        # service 内部调用不绑定用户身份，只继续做项目范围校验。
        pass

    if project_id is not None:
        if claims.project_ids and project_id not in set(claims.project_ids):
            raise _deny_cross_space(
                claims.request_id,
                "Requested project_id is outside delegated project scope.",
            )
        space_projects = set(str(pid) for pid in space["project_ids"])
        if project_id not in space_projects:
            grant_projects = _valid_grant_project_ids(store, space, claims)
            if project_id not in grant_projects:
                raise _deny_cross_space(
                    claims.request_id,
                    "Requested project_id does not belong to this space or a valid grant.",
                )

    return {
        "authorized": True,
        "space_id": str(space["space_id"]),
        "owner_memo_did": owner_did,
        "agent_did": space["agent_did"],
        "project_id": project_id,
    }


# --- T04 直连收口守卫 ---


def _parse_env_flag(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _normalize_path(path: str) -> str:
    raw = str(path or "").strip()
    if "://" in raw:
        raw = urlsplit(raw).path
    raw = raw.split("#", 1)[0].split("?", 1)[0]
    raw = unquote(raw).replace("\\", "/")
    while "//" in raw:
        raw = raw.replace("//", "/")
    if not raw.startswith("/"):
        raw = "/" + raw
    normalized = posixpath.normpath(raw)
    if not normalized.startswith("/"):
        normalized = "/" + normalized
    return normalized.lower()


def should_block_direct_request(
    path: str,
    headers: Mapping[str, str] | None = None,
    enforce: bool | None = None,
) -> tuple[bool, str | None]:
    """按开关判定是否拦截直连请求；enforce=None 时读取环境变量默认 false。"""
    _ = headers  # 保留签名以兼容中间件调用；不信任任何客户端绕过请求头。
    effective = (
        _parse_env_flag(os.environ.get(ENFORCE_GATEWAY_ONLY_ENV))
        if enforce is None
        else bool(enforce)
    )
    if not effective:
        return False, None

    normalized = _normalize_path(path)
    if normalized in ALLOWED_HEALTH_PATHS:
        return False, None
    if normalized in ALLOWED_ACCOUNT_LINK_AUTH_PATHS:
        return False, None
    if normalized == GATEWAY_API_PREFIX or normalized.startswith(
        GATEWAY_API_PREFIX + "/"
    ):
        return False, None
    if normalized in {"/api/v1", "/api/v1/"} or normalized.startswith("/api/v1/"):
        return True, DIRECT_ACCESS_DISABLED_CODE
    for prefix in DIRECT_BLOCKED_PREFIXES:
        if normalized == prefix or normalized.startswith(prefix + "/"):
            return True, DIRECT_ACCESS_DISABLED_CODE
    return False, None


class _ShouldBlockDescriptor:
    """同时支持 DirectAccessGuard.should_block_direct_request(...) 与实例调用。"""

    def __get__(self, obj: Any, objtype: type[Any] | None = None) -> Any:
        def _bound(
            path: str,
            headers: Mapping[str, str] | None = None,
            enforce: bool | None = None,
        ) -> tuple[bool, str | None]:
            effective = enforce
            if effective is None and obj is not None:
                effective = obj.enforced
            return should_block_direct_request(path, headers, enforce=effective)

        return _bound


class DirectAccessGuard:
    """T04 直连收口守卫；默认关闭，读取 MEMO_VAULT_ENFORCE_GATEWAY_ONLY。"""

    ENV_VAR = ENFORCE_GATEWAY_ONLY_ENV
    ERROR_CODE = DIRECT_ACCESS_DISABLED_CODE

    def __init__(self, enforce: bool | None = None) -> None:
        self._enforce = enforce

    @staticmethod
    def enforce_from_env() -> bool:
        return _parse_env_flag(os.environ.get(ENFORCE_GATEWAY_ONLY_ENV))

    @property
    def enforced(self) -> bool:
        if self._enforce is None:
            return self.enforce_from_env()
        return bool(self._enforce)

    should_block_direct_request = _ShouldBlockDescriptor()


__all__ = [
    "ALLOWED_ACCOUNT_LINK_AUTH_PATHS",
    "DIRECT_ACCESS_DISABLED_CODE",
    "DirectAccessGuard",
    "ENFORCE_GATEWAY_ONLY_ENV",
    "assert_agent_space_access",
    "ensure_space_extra_tables",
    "rebind_or_unlink_space_agent",
    "should_block_direct_request",
]
