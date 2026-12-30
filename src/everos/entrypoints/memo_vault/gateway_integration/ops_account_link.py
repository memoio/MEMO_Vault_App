"""历史 Vault 账号持有者显式确认关联操作（T01 / A2）。

严格禁止按同名、同邮箱、同钱包或历史数据相似度自动合并账号。任何历史
Vault 账号与 Gateway 账号的关联，都必须由当前账号持有者提交一次性确认令牌
（challenge + holder_confirmed=true）后显式建立，并全程留存关联前后数据快照，
保证历史项目、记忆、候选、原始资料与授权零丢失。
"""

from __future__ import annotations

import hmac
import json
import secrets
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from .canonical import utc_now_rfc3339
from .canonical import sha256_hex
from .schemas import (
    DelegationClaims,
    GatewayContractError,
    IdStr,
    StrictModel,
)
from .store import GatewayIntegrationStore

CHALLENGE_TTL_SECONDS = 15 * 60
COUNT_KEYS = (
    "projects_count",
    "memories_count",
    "candidates_count",
    "grants_count",
    "artifacts_count",
)

_ACCOUNT_LINK_SCHEMA = """
CREATE TABLE IF NOT EXISTS gateway_account_links (
    link_id TEXT PRIMARY KEY,
    gateway_account_id TEXT NOT NULL,
    owner_memo_did TEXT,
    legacy_vault_user_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    pre_link_counts_json TEXT NOT NULL DEFAULT '{}',
    post_link_counts_json TEXT,
    previous_vault_user_id TEXT,
    previous_namespace TEXT,
    tenant_rebound INTEGER NOT NULL DEFAULT 0,
    dual_tenant_detected INTEGER NOT NULL DEFAULT 0,
    archived_space_ids_json TEXT,
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    unlinked_at TEXT
);
CREATE TABLE IF NOT EXISTS gateway_account_link_challenges (
    challenge_id TEXT PRIMARY KEY,
    link_id TEXT NOT NULL,
    gateway_account_id TEXT NOT NULL,
    owner_memo_did TEXT,
    legacy_vault_user_id TEXT NOT NULL,
    legacy_tenant_db_path TEXT NOT NULL,
    confirmation_code TEXT NOT NULL DEFAULT '',
    expires_at REAL NOT NULL,
    consumed_at TEXT,
    approval_token_hash TEXT,
    approved_at TEXT,
    approved_by_user_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gateway_legacy_tenant_paths (
    namespace TEXT PRIMARY KEY,
    db_path TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_gateway_account_links_legacy
    ON gateway_account_links(legacy_vault_user_id, status);
CREATE INDEX IF NOT EXISTS ix_gateway_account_links_account
    ON gateway_account_links(gateway_account_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_gateway_account_link_challenges_account
    ON gateway_account_link_challenges(gateway_account_id, expires_at);
"""


# --- 严格输入 Schema ---


class AccountLinkPreviewInput(StrictModel):
    legacy_vault_user_id: IdStr
    legacy_tenant_db_path: str | None = None


class AccountLinkConfirmInput(StrictModel):
    challenge_id: IdStr
    holder_confirmed: bool = False
    # 旧的 preview 明文 confirmation_code 仅保留字段兼容，绝不再参与认证。
    confirmation_code: str | None = None
    legacy_approval_token: str | None = None
    legacy_email: str | None = None
    legacy_password: str | None = None


class AccountLinkUnlinkInput(StrictModel):
    link_id: IdStr | None = None
    legacy_vault_user_id: IdStr | None = None


class AccountLinkStatusInput(StrictModel):
    link_id: IdStr | None = None
    legacy_vault_user_id: IdStr | None = None
    status: Literal["pending", "linked", "unlinked", "conflict"] | None = None


class AccountLinkDiscoverInput(StrictModel):
    """安全账号发现严格拒绝客户端传入任意钱包/邮箱，仅使用 RS256 委托 JWT 中的可信声明。"""


# --- 基础工具 ---


def ensure_account_link_tables(conn: sqlite3.Connection) -> None:
    """在根库增量创建账号关联与确认令牌表（幂等，不提交事务）。"""
    for statement in _ACCOUNT_LINK_SCHEMA.split(";"):
        stmt = statement.strip()
        if stmt:
            conn.execute(stmt)
    present = {
        str(row[1])
        for row in conn.execute(
            "PRAGMA table_info(gateway_account_link_challenges)"
        ).fetchall()
    }
    for column, declaration in (
        ("approval_token_hash", "TEXT"),
        ("approved_at", "TEXT"),
        ("approved_by_user_id", "TEXT"),
    ):
        if column not in present:
            conn.execute(
                f"ALTER TABLE gateway_account_link_challenges ADD COLUMN {column} {declaration}"
            )
    link_present = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info(gateway_account_links)").fetchall()
    }
    for column, declaration in (
        ("previous_vault_user_id", "TEXT"),
        ("previous_namespace", "TEXT"),
        ("tenant_rebound", "INTEGER NOT NULL DEFAULT 0"),
        ("dual_tenant_detected", "INTEGER NOT NULL DEFAULT 0"),
        ("archived_space_ids_json", "TEXT"),
    ):
        if column not in link_present:
            conn.execute(
                f"ALTER TABLE gateway_account_links ADD COLUMN {column} {declaration}"
            )


def _parse_input(model_cls: type[Any], payload: Any, request_id: str) -> Any:
    if not isinstance(payload, dict):
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message="Operation input must be a JSON object.",
            request_id=request_id,
        )
    try:
        return model_cls.model_validate(payload)
    except ValidationError as exc:
        field_errors = [
            {
                "field": ".".join(str(p) for p in err.get("loc", ())),
                "code": str(err.get("type", "validation_error")),
                "message": str(err.get("msg", "Invalid field")),
            }
            for err in exc.errors()
        ]
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message="Operation input failed schema validation.",
            request_id=request_id,
            field_errors=field_errors,
        ) from exc


def _meter_events(claims: DelegationClaims, operation_id: str) -> list[dict[str, Any]]:
    observed_at = utc_now_rfc3339()
    return [
        {
            "meter_event_id": (
                f"me_{claims.request_id}_{operation_id.replace('.', '_')}"[:128]
            ),
            "attempt_id": claims.attempt_id,
            "metric": "operation_completed_count",
            "unit": "call",
            "quantity": "1",
            "measurement": "actual",
            "source": "vault",
            "observed_at": observed_at,
        }
    ]


def _gateway_account_id(claims: DelegationClaims) -> str:
    """解析当前 Gateway 账号标识（优先 account_id，其次 MEMO DID）。"""
    for candidate in (claims.account_id, claims.memo_did, claims.owner_memo_did):
        if candidate and str(candidate).strip():
            return str(candidate).strip()
    raise GatewayContractError(
        status_code=403,
        code="PERMISSION_DENIED",
        message="Gateway account identity is required.",
        request_id=claims.request_id,
    )


def _owner_memo_did(claims: DelegationClaims) -> str | None:
    if claims.memo_did:
        return str(claims.memo_did)
    if claims.owner_memo_did:
        return str(claims.owner_memo_did)
    return None


def _space_owner_memo_did(
    claims: DelegationClaims, fallback_owner_memo_did: str | None = None
) -> str | None:
    """解析与 dispatcher 一致的 Gateway 空间 owner DID。"""
    if claims.owner_memo_did:
        return str(claims.owner_memo_did)
    if claims.memo_did:
        return str(claims.memo_did)
    if claims.account_id:
        return f"did:memo:account:{claims.account_id}"
    if fallback_owner_memo_did:
        return str(fallback_owner_memo_did)
    return None


def _canonical_tenant_path(root_store: Any, namespace: str) -> Path:
    if namespace == "legacy":
        return Path(root_store.database_path)
    return Path(root_store.data_dir) / "users" / namespace / "vault.sqlite3"


def _lease_legacy_tenant(
    root_store: Any,
    db: sqlite3.Connection,
    *,
    legacy_vault_user_id: str,
    explicit_path: str | None,
    request_id: str,
) -> tuple[str, Path]:
    """解析历史账号真实 namespace，并把显式测试路径与租户库解析打通。"""
    explicit = Path(explicit_path).resolve() if explicit_path else None
    row = db.execute(
        "SELECT namespace FROM vault_user_spaces WHERE user_id = ?",
        (legacy_vault_user_id,),
    ).fetchone()
    namespace = str(row["namespace"]) if row is not None else None

    if namespace is None:
        if explicit is None:
            raise GatewayContractError(
                status_code=404,
                code="LEGACY_TENANT_NOT_FOUND",
                message="Legacy Vault account has no bound tenant space.",
                request_id=request_id,
            )
        derived: str | None = None
        try:
            users_dir = (Path(root_store.data_dir) / "users").resolve()
        except OSError:
            users_dir = Path(root_store.data_dir) / "users"
        if (
            explicit.name == "vault.sqlite3"
            and explicit.parent.parent == users_dir
            and len(explicit.parent.name) == 32
            and all(c in "0123456789abcdef" for c in explicit.parent.name)
        ):
            derived = explicit.parent.name
        elif explicit == Path(root_store.database_path).resolve():
            derived = "legacy"
        namespace = derived or uuid.uuid4().hex
        db.execute(
            "INSERT OR IGNORE INTO vault_user_spaces (user_id, namespace) VALUES (?, ?)",
            (legacy_vault_user_id, namespace),
        )

    canonical = _canonical_tenant_path(root_store, namespace)
    tenant_path = explicit if explicit is not None and explicit.is_file() else canonical
    if not tenant_path.is_file():
        raise GatewayContractError(
            status_code=404,
            code="LEGACY_TENANT_NOT_FOUND",
            message="Legacy Vault tenant database was not found.",
            request_id=request_id,
        )
    tenant_path = tenant_path.resolve()
    db.execute(
        """INSERT INTO gateway_legacy_tenant_paths (namespace, db_path, updated_at)
           VALUES (?, ?, ?)
           ON CONFLICT(namespace) DO UPDATE SET
               db_path = excluded.db_path,
               updated_at = excluded.updated_at""",
        (namespace, str(tenant_path), utc_now_rfc3339()),
    )
    return namespace, tenant_path


def _legacy_project_ids(tenant_path: Path) -> list[str]:
    """读取历史租户库 project_spaces 中的全部 project_id（去重保序）。"""
    if not tenant_path.is_file():
        return []
    uri = f"{tenant_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "project_spaces" not in tables:
            return []
        rows = conn.execute(
            """SELECT project_id, parent_project_id
               FROM project_spaces
               ORDER BY CASE WHEN parent_project_id IS NULL OR parent_project_id = ''
                             THEN 0 ELSE 1 END,
                        created_at, project_id"""
        ).fetchall()
    finally:
        conn.close()
    project_ids: list[str] = []
    seen: set[str] = set()
    for row in rows:
        project_id = str(row["project_id"])
        if project_id and project_id not in seen:
            seen.add(project_id)
            project_ids.append(project_id)
    return project_ids


def _upsert_linked_space(
    db: sqlite3.Connection,
    *,
    environment: str,
    owner_memo_did: str,
    legacy_vault_user_id: str,
    legacy_namespace: str,
    project_ids: list[str],
    display_name: str,
    description: str,
    now_iso: str,
) -> str:
    """创建或重新激活指向历史租户 namespace 的 Gateway 空间。"""
    client_space_key = f"legacy:{legacy_vault_user_id}"
    root_project_id = project_ids[0] if project_ids else ""
    project_ids_json = json.dumps(project_ids, separators=(",", ":"))
    existing = db.execute(
        """SELECT space_id FROM gateway_agent_spaces
           WHERE environment = ? AND owner_memo_did = ? AND client_space_key = ?""",
        (environment, owner_memo_did, client_space_key),
    ).fetchone()
    if existing is not None:
        space_id = str(existing["space_id"])
        db.execute(
            """UPDATE gateway_agent_spaces
               SET vault_user_id = ?, namespace = ?,
                   platform = 'memo_vault_legacy',
                   display_name = ?, description = ?,
                   root_project_id = ?, project_ids_json = ?,
                   revision = revision + 1, status = 'active', updated_at = ?
               WHERE space_id = ?""",
            (
                legacy_vault_user_id,
                legacy_namespace,
                display_name,
                description,
                root_project_id,
                project_ids_json,
                now_iso,
                space_id,
            ),
        )
        return space_id
    space_id = f"vs_legacy_{uuid.uuid4().hex[:12]}"
    db.execute(
        """INSERT INTO gateway_agent_spaces
           (space_id, environment, owner_memo_did, vault_user_id, namespace,
            client_space_key, platform, display_name, description, agent_did,
            root_project_id, project_ids_json, revision, status, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, 'memo_vault_legacy', ?, ?, NULL, ?, ?, 1,
                   'active', ?, ?)""",
        (
            space_id,
            environment,
            owner_memo_did,
            legacy_vault_user_id,
            legacy_namespace,
            client_space_key,
            display_name,
            description,
            root_project_id,
            project_ids_json,
            now_iso,
            now_iso,
        ),
    )
    return space_id


def snapshot_legacy_counts(tenant_db_path: Path | str) -> dict[str, int]:
    """只读统计历史租户库中项目、记忆、候选、授权与原始资料行数快照。"""
    path = Path(tenant_db_path)
    counts = {key: 0 for key in COUNT_KEYS}
    if not path.is_file():
        return counts
    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        mapping = {
            "projects_count": "project_spaces",
            "memories_count": "memories",
            "candidates_count": "candidates",
            "grants_count": "export_grants",
            "artifacts_count": "vault_artifact_versions",
        }
        for key, table in mapping.items():
            if table in tables:
                row = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
                counts[key] = int(row["n"]) if row is not None else 0
    finally:
        conn.close()
    return counts


def _canonical_counts(counts: dict[str, Any]) -> dict[str, int]:
    return {key: int(counts.get(key, 0)) for key in COUNT_KEYS}


def _dumps_counts(counts: dict[str, int]) -> str:
    return json.dumps(counts, sort_keys=True, separators=(",", ":"))


def _loads_counts(raw: Any) -> dict[str, int]:
    if not raw:
        return {key: 0 for key in COUNT_KEYS}
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return {key: 0 for key in COUNT_KEYS}
    if not isinstance(parsed, dict):
        return {key: 0 for key in COUNT_KEYS}
    return _canonical_counts(parsed)


def _resolve_legacy_tenant_path(
    store: GatewayIntegrationStore,
    legacy_vault_user_id: str,
    explicit_path: str | None,
    *,
    request_id: str,
    require_user: bool,
) -> Path:
    root_store = store.root_store
    if explicit_path and explicit_path.strip():
        raw_path = Path(explicit_path.strip())
        if not raw_path.is_absolute() and not raw_path.is_file():
            raw_path = root_store.data_dir / raw_path
        if not raw_path.is_file():
            raise GatewayContractError(
                status_code=404,
                code="LEGACY_TENANT_NOT_FOUND",
                message="Legacy Vault tenant database was not found.",
                request_id=request_id,
            )
        return raw_path.resolve()

    with root_store.connect() as db:
        if require_user:
            user_row = db.execute(
                "SELECT id FROM vault_email_users WHERE id = ?",
                (legacy_vault_user_id,),
            ).fetchone()
            if user_row is None:
                raise GatewayContractError(
                    status_code=404,
                    code="LEGACY_ACCOUNT_NOT_FOUND",
                    message="Legacy Vault account was not found.",
                    request_id=request_id,
                )
        space_row = db.execute(
            "SELECT namespace FROM vault_user_spaces WHERE user_id = ?",
            (legacy_vault_user_id,),
        ).fetchone()
    if space_row is None:
        raise GatewayContractError(
            status_code=404,
            code="LEGACY_TENANT_NOT_FOUND",
            message="Legacy Vault account has no bound tenant space.",
            request_id=request_id,
        )
    namespace = str(space_row["namespace"])
    if namespace == "legacy":
        path = root_store.database_path
    else:
        path = root_store.data_dir / "users" / namespace / "vault.sqlite3"
    if not path.is_file():
        raise GatewayContractError(
            status_code=404,
            code="LEGACY_TENANT_NOT_FOUND",
            message="Legacy Vault tenant database was not found.",
            request_id=request_id,
        )
    return path.resolve()


def _tenant_path_for_link(
    store: GatewayIntegrationStore,
    db: sqlite3.Connection,
    link_row: sqlite3.Row,
) -> Path | None:
    challenge = db.execute(
        """SELECT legacy_tenant_db_path FROM gateway_account_link_challenges
           WHERE link_id = ? ORDER BY created_at DESC LIMIT 1""",
        (str(link_row["link_id"]),),
    ).fetchone()
    if challenge is not None and str(challenge["legacy_tenant_db_path"]).strip():
        return Path(str(challenge["legacy_tenant_db_path"]))
    try:
        return _resolve_legacy_tenant_path(
            store,
            str(link_row["legacy_vault_user_id"]),
            None,
            request_id="",
            require_user=False,
        )
    except GatewayContractError:
        return None


def _serialize_link(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    pre = _loads_counts(row["pre_link_counts_json"])
    raw_post = row["post_link_counts_json"]
    post = _loads_counts(raw_post) if raw_post else None
    tenant_rebound = bool(row["tenant_rebound"]) if "tenant_rebound" in keys else False
    dual_tenant_detected = (
        bool(row["dual_tenant_detected"]) if "dual_tenant_detected" in keys else False
    )
    return {
        "link_id": str(row["link_id"]),
        "gateway_account_id": str(row["gateway_account_id"]),
        "owner_memo_did": str(row["owner_memo_did"])
        if row["owner_memo_did"] is not None
        else None,
        "legacy_vault_user_id": str(row["legacy_vault_user_id"]),
        "status": str(row["status"]),
        "pre_link_counts": pre,
        "post_link_counts": post,
        "counts_preserved": bool(post == pre) if post is not None else None,
        "tenant_rebound": tenant_rebound,
        "dual_tenant_detected": dual_tenant_detected,
        "unified_namespace_active": bool(
            str(row["status"]) == "linked" and tenant_rebound
        ),
        "created_at": str(row["created_at"]),
        "confirmed_at": str(row["confirmed_at"])
        if row["confirmed_at"] is not None
        else None,
        "unlinked_at": str(row["unlinked_at"])
        if row["unlinked_at"] is not None
        else None,
    }


def _tenant_has_business_data(tenant_db_path: Path | str) -> bool:
    """严格判定租户库是否存在任何业务数据（零删除/禁止覆盖双边有数据租户）。"""
    path = Path(tenant_db_path)
    if not path.is_file():
        return False
    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        check_tables = (
            "project_spaces",
            "memories",
            "candidates",
            "export_grants",
            "vault_artifact_versions",
            "data_vault_records",
            "agent_vault_deliveries",
            "import_batches",
        )
        for table in check_tables:
            if table in tables:
                row = conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                if row is not None:
                    return True
    finally:
        conn.close()
    return False


def _find_active_memo_did_binding_conflict(
    db: sqlite3.Connection,
    *,
    environment: str,
    legacy_vault_user_id: str,
    allowed_owner_did: str | None,
    account_id: str | None,
) -> sqlite3.Row | None:
    """检查同一历史 Vault 用户是否已被其他 Gateway owner_memo_did 绑定为活跃租户。"""
    synthetic_self = f"did:memo:account:{account_id}" if account_id else ""
    rows = db.execute(
        """SELECT environment, memo_did, vault_user_id, namespace, account_id
           FROM vault_memo_did_links
           WHERE environment = ? AND vault_user_id = ? AND status = 'active'""",
        (environment, legacy_vault_user_id),
    ).fetchall()
    for row in rows:
        bound_did = str(row["memo_did"] or "")
        bound_acc = str(row["account_id"] or "")
        if allowed_owner_did and bound_did == allowed_owner_did:
            continue
        if account_id and (bound_acc == account_id or bound_did == synthetic_self):
            continue
        return row
    return None


def _iso_from_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _find_legacy_conflict(
    db: sqlite3.Connection,
    *,
    legacy_vault_user_id: str,
    gateway_account_id: str,
    exclude_link_id: str | None = None,
) -> sqlite3.Row | None:
    clauses = [
        "legacy_vault_user_id = ?",
        "gateway_account_id != ?",
        "status IN ('pending', 'linked')",
    ]
    params: list[Any] = [legacy_vault_user_id, gateway_account_id]
    if exclude_link_id is not None:
        clauses.append("link_id != ?")
        params.append(exclude_link_id)
    return db.execute(
        "SELECT * FROM gateway_account_links WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at DESC, link_id DESC LIMIT 1",
        params,
    ).fetchone()


def _raise_conflict(row: sqlite3.Row, request_id: str) -> None:
    raise GatewayContractError(
        status_code=409,
        code="LEGACY_ACCOUNT_CONFLICT",
        message=(
            "Legacy Vault account is already bound to another Gateway account; "
            "automatic merge is forbidden."
        ),
        request_id=request_id,
    )


# --- 4 个账务关联操作 ---


def op_account_link_preview(
    store: GatewayIntegrationStore,
    claims: DelegationClaims,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """统计历史账号数据并签发 15 分钟一次性持有者确认令牌。"""
    inp = _parse_input(AccountLinkPreviewInput, payload, claims.request_id)
    gateway_account_id = _gateway_account_id(claims)
    owner_memo_did = _owner_memo_did(claims)
    tenant_path = _resolve_legacy_tenant_path(
        store,
        inp.legacy_vault_user_id,
        inp.legacy_tenant_db_path,
        request_id=claims.request_id,
        require_user=bool(not inp.legacy_tenant_db_path),
    )
    pre_counts = snapshot_legacy_counts(tenant_path)

    now_iso = utc_now_rfc3339()
    now_ts = time.time()
    expires_at = now_ts + CHALLENGE_TTL_SECONDS
    challenge_id = f"alinkc_{uuid.uuid4().hex}"

    root_store = store.root_store
    with root_store.connect() as db:
        ensure_account_link_tables(db)
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        conflict = _find_legacy_conflict(
            db,
            legacy_vault_user_id=inp.legacy_vault_user_id,
            gateway_account_id=gateway_account_id,
        )
        if conflict is not None:
            _raise_conflict(conflict, claims.request_id)

        already_linked = db.execute(
            """SELECT * FROM gateway_account_links
               WHERE legacy_vault_user_id = ? AND gateway_account_id = ?
                 AND status = 'linked' LIMIT 1""",
            (inp.legacy_vault_user_id, gateway_account_id),
        ).fetchone()
        if already_linked is not None:
            raise GatewayContractError(
                status_code=409,
                code="LEGACY_ACCOUNT_ALREADY_LINKED",
                message="Legacy Vault account is already linked to this Gateway account.",
                request_id=claims.request_id,
            )

        pending = db.execute(
            """SELECT * FROM gateway_account_links
               WHERE legacy_vault_user_id = ? AND gateway_account_id = ?
                 AND status = 'pending'
               ORDER BY created_at DESC, link_id DESC LIMIT 1""",
            (inp.legacy_vault_user_id, gateway_account_id),
        ).fetchone()
        if pending is not None:
            link_id = str(pending["link_id"])
            db.execute(
                """UPDATE gateway_account_links
                   SET owner_memo_did = ?, pre_link_counts_json = ?
                   WHERE link_id = ?""",
                (
                    owner_memo_did,
                    _dumps_counts(pre_counts),
                    link_id,
                ),
            )
        else:
            link_id = f"alink_{uuid.uuid4().hex[:20]}"
            db.execute(
                """INSERT INTO gateway_account_links
                   (link_id, gateway_account_id, owner_memo_did,
                    legacy_vault_user_id, status, pre_link_counts_json,
                    post_link_counts_json, created_at, confirmed_at, unlinked_at)
                   VALUES (?, ?, ?, ?, 'pending', ?, NULL, ?, NULL, NULL)""",
                (
                    link_id,
                    gateway_account_id,
                    owner_memo_did,
                    inp.legacy_vault_user_id,
                    _dumps_counts(pre_counts),
                    now_iso,
                ),
            )

        # 新令牌签发后旧未消费令牌立即失效，确保一次性语义。
        db.execute(
            """UPDATE gateway_account_link_challenges
               SET consumed_at = ?
               WHERE link_id = ? AND consumed_at IS NULL""",
            (now_iso, link_id),
        )
        db.execute(
            """INSERT INTO gateway_account_link_challenges
               (challenge_id, link_id, gateway_account_id, owner_memo_did,
                legacy_vault_user_id, legacy_tenant_db_path, confirmation_code,
                expires_at, consumed_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)""",
            (
                challenge_id,
                link_id,
                gateway_account_id,
                owner_memo_did,
                inp.legacy_vault_user_id,
                str(tenant_path),
                "",
                expires_at,
                now_iso,
            ),
        )

    result = {
        "challenge_id": challenge_id,
        "gateway_account_id": gateway_account_id,
        "owner_memo_did": owner_memo_did,
        "legacy_vault_user_id": inp.legacy_vault_user_id,
        "status": "pending",
        "conflict": False,
        "holder_confirmation_required": True,
        "verification_methods": [
            "legacy_password",
            "legacy_session_approval",
        ],
        "pre_link_counts": pre_counts,
        "expires_at": _iso_from_epoch(expires_at),
        "expires_in_seconds": CHALLENGE_TTL_SECONDS,
    }
    return result, _meter_events(claims, "account.link.preview")


def _verification_required(request_id: str) -> None:
    raise GatewayContractError(
        status_code=403,
        code="LEGACY_IDENTITY_VERIFICATION_REQUIRED",
        message=(
            "Independent legacy Vault account verification is required: provide "
            "legacy_approval_token or legacy_email + legacy_password."
        ),
        request_id=request_id,
    )


def _verification_failed(request_id: str) -> None:
    raise GatewayContractError(
        status_code=403,
        code="LEGACY_IDENTITY_VERIFICATION_FAILED",
        message="Legacy Vault account identity verification failed.",
        request_id=request_id,
    )


def _verify_legacy_identity(
    db: sqlite3.Connection,
    challenge: sqlite3.Row,
    inp: AccountLinkConfirmInput,
    request_id: str,
) -> str:
    """仅接受独立历史账号审批令牌或历史账号邮箱+密码，旧确认码一律拒绝。"""
    legacy_vault_user_id = str(challenge["legacy_vault_user_id"])
    token = (inp.legacy_approval_token or "").strip()
    email = (inp.legacy_email or "").strip()
    password = inp.legacy_password or ""

    if token:
        stored_hash = challenge["approval_token_hash"]
        approved_by = challenge["approved_by_user_id"]
        if (
            not stored_hash
            or not approved_by
            or str(approved_by) != legacy_vault_user_id
            or not hmac.compare_digest(
                str(stored_hash), sha256_hex(token.encode("utf-8"))
            )
        ):
            _verification_failed(request_id)
        return "legacy_session_approval"

    if email and password:
        user = db.execute(
            """SELECT id, email, password_hash
               FROM vault_email_users WHERE id = ?""",
            (legacy_vault_user_id,),
        ).fetchone()
        if user is None:
            _verification_failed(request_id)
        stored_email = str(user["email"] or "").strip().lower()
        if not hmac.compare_digest(stored_email, email.lower()):
            _verification_failed(request_id)
        from ..auth import verify_password

        if not verify_password(password, str(user["password_hash"] or "")):
            _verification_failed(request_id)
        return "legacy_password"

    _verification_required(request_id)
    return ""


def approve_account_link_challenge(
    root_store: Any,
    *,
    challenge_id: str,
    approved_by_user_id: str,
    request_id: str = "",
) -> dict[str, Any]:
    """由已登录的历史 Vault 账号本人签发一次性高熵 legacy_approval_token。"""
    now_iso = utc_now_rfc3339()
    now_ts = time.time()
    with root_store.connect() as db:
        ensure_account_link_tables(db)
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        challenge = db.execute(
            """SELECT * FROM gateway_account_link_challenges
               WHERE challenge_id = ?""",
            (challenge_id,),
        ).fetchone()
        if challenge is None:
            raise GatewayContractError(
                status_code=404,
                code="ACCOUNT_LINK_CHALLENGE_NOT_FOUND",
                message="Account link challenge was not found.",
                request_id=request_id,
            )
        if challenge["consumed_at"] is not None:
            raise GatewayContractError(
                status_code=409,
                code="ACCOUNT_LINK_CHALLENGE_CONSUMED",
                message="Account link challenge has already been consumed.",
                request_id=request_id,
            )
        if float(challenge["expires_at"]) <= now_ts:
            raise GatewayContractError(
                status_code=409,
                code="ACCOUNT_LINK_CHALLENGE_EXPIRED",
                message="Account link challenge has expired.",
                request_id=request_id,
            )
        legacy_vault_user_id = str(challenge["legacy_vault_user_id"])
        if str(approved_by_user_id) != legacy_vault_user_id:
            raise GatewayContractError(
                status_code=403,
                code="LEGACY_IDENTITY_VERIFICATION_FAILED",
                message=(
                    "Only the logged-in legacy Vault account holder can approve "
                    "this account link challenge."
                ),
                request_id=request_id,
            )
        token = f"lat_{secrets.token_urlsafe(32)}"
        token_hash = sha256_hex(token.encode("utf-8"))
        db.execute(
            """UPDATE gateway_account_link_challenges
               SET approval_token_hash = ?, approved_at = ?,
                   approved_by_user_id = ?
               WHERE challenge_id = ?""",
            (token_hash, now_iso, approved_by_user_id, challenge_id),
        )
        expires_at = float(challenge["expires_at"])
    return {
        "challenge_id": challenge_id,
        "legacy_vault_user_id": legacy_vault_user_id,
        "legacy_approval_token": token,
        "approved_at": now_iso,
        "approved_by_user_id": approved_by_user_id,
        "expires_at": _iso_from_epoch(expires_at),
        "verification_method": "legacy_session_approval",
    }


def op_account_link_confirm(
    store: GatewayIntegrationStore,
    claims: DelegationClaims,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """校验一次性确认令牌与账号归属，建立 linked 映射并核对数据零丢失。"""
    inp = _parse_input(AccountLinkConfirmInput, payload, claims.request_id)
    if inp.holder_confirmed is not True:
        raise GatewayContractError(
            status_code=403,
            code="HOLDER_CONFIRMATION_REQUIRED",
            message="Legacy account holder confirmation is required to link accounts.",
            request_id=claims.request_id,
        )
    gateway_account_id = _gateway_account_id(claims)
    owner_memo_did = _owner_memo_did(claims)
    space_owner_did = _space_owner_memo_did(claims, owner_memo_did)

    now_iso = utc_now_rfc3339()
    now_ts = time.time()
    root_store = store.root_store
    with root_store.connect() as db:
        ensure_account_link_tables(db)
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        challenge = db.execute(
            """SELECT * FROM gateway_account_link_challenges
               WHERE challenge_id = ?""",
            (inp.challenge_id,),
        ).fetchone()
        if challenge is None:
            raise GatewayContractError(
                status_code=404,
                code="ACCOUNT_LINK_CHALLENGE_NOT_FOUND",
                message="Account link challenge was not found.",
                request_id=claims.request_id,
            )
        if str(challenge["gateway_account_id"]) != gateway_account_id:
            raise GatewayContractError(
                status_code=403,
                code="ACCOUNT_LINK_CHALLENGE_FORBIDDEN",
                message="Account link challenge belongs to another Gateway account.",
                request_id=claims.request_id,
            )
        if challenge["consumed_at"] is not None:
            raise GatewayContractError(
                status_code=409,
                code="ACCOUNT_LINK_CHALLENGE_CONSUMED",
                message="Account link challenge has already been consumed.",
                request_id=claims.request_id,
            )
        if float(challenge["expires_at"]) <= now_ts:
            raise GatewayContractError(
                status_code=409,
                code="ACCOUNT_LINK_CHALLENGE_EXPIRED",
                message="Account link challenge has expired.",
                request_id=claims.request_id,
            )
        verified_via = _verify_legacy_identity(
            db, challenge, inp, claims.request_id
        )

        link_id = str(challenge["link_id"])
        link = db.execute(
            "SELECT * FROM gateway_account_links WHERE link_id = ?", (link_id,)
        ).fetchone()
        if link is None:
            raise GatewayContractError(
                status_code=404,
                code="ACCOUNT_LINK_NOT_FOUND",
                message="Account link record was not found.",
                request_id=claims.request_id,
            )
        if str(link["gateway_account_id"]) != gateway_account_id:
            raise GatewayContractError(
                status_code=403,
                code="ACCOUNT_LINK_FORBIDDEN",
                message="Account link belongs to another Gateway account.",
                request_id=claims.request_id,
            )
        if str(link["status"]) != "pending":
            raise GatewayContractError(
                status_code=409,
                code="ACCOUNT_LINK_NOT_PENDING",
                message="Account link record is not pending confirmation.",
                request_id=claims.request_id,
            )

        legacy_vault_user_id = str(link["legacy_vault_user_id"])
        conflict = _find_legacy_conflict(
            db,
            legacy_vault_user_id=legacy_vault_user_id,
            gateway_account_id=gateway_account_id,
            exclude_link_id=link_id,
        )
        if conflict is not None:
            _raise_conflict(conflict, claims.request_id)

        linked_owner_did = space_owner_did or owner_memo_did or (
            f"did:memo:account:{claims.account_id}" if claims.account_id else ""
        )
        if not linked_owner_did:
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Gateway account identity is required to bind a legacy space.",
                request_id=claims.request_id,
            )
        binding_conflict = _find_active_memo_did_binding_conflict(
            db,
            environment=claims.environment,
            legacy_vault_user_id=legacy_vault_user_id,
            allowed_owner_did=linked_owner_did,
            account_id=claims.account_id,
        )
        if binding_conflict is not None:
            _raise_conflict(binding_conflict, claims.request_id)

        pre_counts = _loads_counts(link["pre_link_counts_json"])
        tenant_path = Path(str(challenge["legacy_tenant_db_path"]))
        post_counts = snapshot_legacy_counts(tenant_path)
        if post_counts != pre_counts:
            db.execute(
                """UPDATE gateway_account_links
                   SET status = 'conflict', post_link_counts_json = ?
                   WHERE link_id = ?""",
                (_dumps_counts(post_counts), link_id),
            )
            db.commit()
            raise GatewayContractError(
                status_code=409,
                code="LEGACY_ACCOUNT_DATA_MISMATCH",
                message=(
                    "Legacy account data counts changed during linking; "
                    "link aborted to prevent data loss."
                ),
                request_id=claims.request_id,
            )

        legacy_namespace, tenant_path = _lease_legacy_tenant(
            root_store,
            db,
            legacy_vault_user_id=legacy_vault_user_id,
            explicit_path=str(challenge["legacy_tenant_db_path"] or "") or None,
            request_id=claims.request_id,
        )
        linked_project_ids = _legacy_project_ids(tenant_path)
        user_row = db.execute(
            "SELECT email, display_name FROM vault_email_users WHERE id = ?",
            (legacy_vault_user_id,),
        ).fetchone()
        legacy_display_name = (
            (str(user_row["display_name"] or "").strip() if user_row else "")
            or (str(user_row["email"] or "").strip() if user_row else "")
            or f"Legacy Vault {legacy_vault_user_id}"
        )

        # 统一数据归属：仅在 Gateway 当前未绑定租户或仅绑定空占位租户时重绑到历史租户；
        # 若 Gateway 已有业务数据则禁止自动合并或覆盖，保持双租户并存。
        cur_link = db.execute(
            """SELECT environment, memo_did, vault_user_id, namespace, account_id
               FROM vault_memo_did_links
               WHERE environment = ? AND memo_did = ?""",
            (claims.environment, linked_owner_did),
        ).fetchone()
        previous_vault_user_id: str | None = None
        previous_namespace: str | None = None
        tenant_rebound = False
        dual_tenant_detected = False
        clean_acc = (claims.account_id or "").strip()
        if cur_link is None:
            db.execute(
                """INSERT INTO vault_memo_did_links
                   (environment, memo_did, vault_user_id, namespace, account_id, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 'active', ?, ?)""",
                (
                    claims.environment,
                    linked_owner_did,
                    legacy_vault_user_id,
                    legacy_namespace,
                    clean_acc,
                    now_iso,
                    now_iso,
                ),
            )
            tenant_rebound = True
        else:
            cur_uid = str(cur_link["vault_user_id"])
            cur_ns = str(cur_link["namespace"])
            if cur_uid == legacy_vault_user_id and cur_ns == legacy_namespace:
                tenant_rebound = True
                if clean_acc and not cur_link["account_id"]:
                    db.execute(
                        """UPDATE vault_memo_did_links
                           SET account_id = ?, updated_at = ?
                           WHERE environment = ? AND memo_did = ?""",
                        (clean_acc, now_iso, claims.environment, linked_owner_did),
                    )
            else:
                cur_path = _canonical_tenant_path(root_store, cur_ns)
                has_gateway_data = _tenant_has_business_data(cur_path)
                if has_gateway_data:
                    tenant_rebound = False
                    dual_tenant_detected = True
                else:
                    previous_vault_user_id = cur_uid
                    previous_namespace = cur_ns
                    db.execute(
                        """UPDATE vault_memo_did_links
                           SET vault_user_id = ?, namespace = ?,
                               account_id = CASE WHEN ? != '' THEN ? ELSE account_id END,
                               status = 'active', updated_at = ?
                           WHERE environment = ? AND memo_did = ?""",
                        (
                            legacy_vault_user_id,
                            legacy_namespace,
                            clean_acc,
                            clean_acc,
                            now_iso,
                            claims.environment,
                            linked_owner_did,
                        ),
                    )
                    tenant_rebound = True

        linked_space_id = _upsert_linked_space(
            db,
            environment=claims.environment,
            owner_memo_did=linked_owner_did,
            legacy_vault_user_id=legacy_vault_user_id,
            legacy_namespace=legacy_namespace,
            project_ids=linked_project_ids,
            display_name=legacy_display_name[:80],
            description="Linked historical MEMO Vault account space",
            now_iso=now_iso,
        )

        # 若为解除关联后重新关联，按 archived_space_ids_json 精确恢复关联期间创建的 Gateway 空间（零重复、零丢失）
        restored_space_ids: list[str] = [linked_space_id]
        prev_unlinked_rows = db.execute(
            """SELECT archived_space_ids_json FROM gateway_account_links
               WHERE gateway_account_id = ? AND legacy_vault_user_id = ?
                 AND status = 'unlinked' AND archived_space_ids_json IS NOT NULL
               ORDER BY unlinked_at DESC, created_at DESC LIMIT 1""",
            (gateway_account_id, legacy_vault_user_id),
        ).fetchall()
        restore_candidates: set[str] = set()
        for prev_row in prev_unlinked_rows:
            try:
                parsed_ids = json.loads(str(prev_row["archived_space_ids_json"] or "[]"))
                if isinstance(parsed_ids, list):
                    restore_candidates.update(str(sid) for sid in parsed_ids if sid)
            except (TypeError, ValueError):
                pass
        for sid in sorted(restore_candidates):
            if sid == linked_space_id:
                continue
            updated_cur = db.execute(
                """UPDATE gateway_agent_spaces
                   SET status = 'active', revision = revision + 1, updated_at = ?
                   WHERE space_id = ? AND environment = ? AND owner_memo_did = ?
                     AND vault_user_id = ? AND namespace = ? AND status = 'archived'""",
                (
                    now_iso,
                    sid,
                    claims.environment,
                    linked_owner_did,
                    legacy_vault_user_id,
                    legacy_namespace,
                ),
            )
            if updated_cur.rowcount > 0:
                restored_space_ids.append(sid)

        db.execute(
            """UPDATE gateway_account_link_challenges
               SET consumed_at = ? WHERE challenge_id = ?""",
            (now_iso, inp.challenge_id),
        )
        db.execute(
            """UPDATE gateway_account_links
               SET status = 'linked', owner_memo_did = ?,
                   post_link_counts_json = ?, confirmed_at = ?,
                   previous_vault_user_id = ?, previous_namespace = ?,
                   tenant_rebound = ?, dual_tenant_detected = ?,
                   archived_space_ids_json = NULL
               WHERE link_id = ?""",
            (
                linked_owner_did,
                _dumps_counts(post_counts),
                now_iso,
                previous_vault_user_id,
                previous_namespace,
                1 if tenant_rebound else 0,
                1 if dual_tenant_detected else 0,
                link_id,
            ),
        )
        fresh = db.execute(
            "SELECT * FROM gateway_account_links WHERE link_id = ?", (link_id,)
        ).fetchone()

    assert fresh is not None
    result = _serialize_link(fresh)
    result.update(
        {
            "holder_confirmed": True,
            "pre_link_counts": pre_counts,
            "post_link_counts": post_counts,
            "counts_preserved": pre_counts == post_counts,
            "zero_data_loss": pre_counts == post_counts,
            "verified_via": verified_via,
            "linked_space_id": linked_space_id,
            "restored_space_ids": restored_space_ids,
            "linked_project_ids": linked_project_ids,
            "tenant_rebound": tenant_rebound,
            "dual_tenant_detected": dual_tenant_detected,
        }
    )
    return result, _meter_events(claims, "account.link.confirm")


def op_account_link_unlink(
    store: GatewayIntegrationStore,
    claims: DelegationClaims,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """仅允许原关联 Gateway 账号解除关联，绝不删除任何历史业务数据。"""
    inp = _parse_input(AccountLinkUnlinkInput, payload, claims.request_id)
    gateway_account_id = _gateway_account_id(claims)
    now_iso = utc_now_rfc3339()
    root_store = store.root_store

    with root_store.connect() as db:
        ensure_account_link_tables(db)
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        row: sqlite3.Row | None = None
        if inp.link_id:
            row = db.execute(
                "SELECT * FROM gateway_account_links WHERE link_id = ?",
                (inp.link_id,),
            ).fetchone()
        elif inp.legacy_vault_user_id:
            row = db.execute(
                """SELECT * FROM gateway_account_links
                   WHERE legacy_vault_user_id = ? AND gateway_account_id = ?
                   ORDER BY CASE WHEN status = 'linked' THEN 0 ELSE 1 END,
                            created_at DESC, link_id DESC
                   LIMIT 1""",
                (inp.legacy_vault_user_id, gateway_account_id),
            ).fetchone()
        else:
            row = db.execute(
                """SELECT * FROM gateway_account_links
                   WHERE gateway_account_id = ? AND status = 'linked'
                   ORDER BY confirmed_at DESC, created_at DESC, link_id DESC
                   LIMIT 1""",
                (gateway_account_id,),
            ).fetchone()
        if row is None:
            raise GatewayContractError(
                status_code=404,
                code="ACCOUNT_LINK_NOT_FOUND",
                message="Account link record was not found.",
                request_id=claims.request_id,
            )
        if str(row["gateway_account_id"]) != gateway_account_id:
            raise GatewayContractError(
                status_code=403,
                code="ACCOUNT_LINK_FORBIDDEN",
                message="Only the originally linked Gateway account can unlink.",
                request_id=claims.request_id,
            )
        if str(row["status"]) != "linked":
            raise GatewayContractError(
                status_code=409,
                code="ACCOUNT_LINK_NOT_ACTIVE",
                message="Account link is not in linked state.",
                request_id=claims.request_id,
            )

        tenant_path = _tenant_path_for_link(store, db, row)
        after_unlink_counts = (
            snapshot_legacy_counts(tenant_path)
            if tenant_path is not None
            else {key: 0 for key in COUNT_KEYS}
        )
        db.execute(
            """UPDATE gateway_account_links
               SET status = 'unlinked', unlinked_at = ?
               WHERE link_id = ?""",
            (now_iso, str(row["link_id"])),
        )
        legacy_vault_user_id = str(row["legacy_vault_user_id"])
        archived_space_id: str | None = None
        space_owner = str(row["owner_memo_did"] or "") or (
            _space_owner_memo_did(claims, None) or ""
        )
        if space_owner:
            space_row = db.execute(
                """SELECT space_id FROM gateway_agent_spaces
                   WHERE environment = ? AND owner_memo_did = ?
                     AND client_space_key = ?""",
                (
                    claims.environment,
                    space_owner,
                    f"legacy:{legacy_vault_user_id}",
                ),
            ).fetchone()
        else:
            space_row = db.execute(
                """SELECT space_id FROM gateway_agent_spaces
                   WHERE environment = ? AND client_space_key = ?
                     AND vault_user_id = ?""",
                (
                    claims.environment,
                    f"legacy:{legacy_vault_user_id}",
                    legacy_vault_user_id,
                ),
            ).fetchone()
        # 同步归档该历史账号关联期间创建的全部 Gateway 活跃空间，彻底阻止解除关联后继续读取原租户记忆与资料
        archived_space_ids: list[str] = []
        archived_space_id: str | None = None
        if space_owner:
            active_spaces = db.execute(
                """SELECT space_id, client_space_key FROM gateway_agent_spaces
                   WHERE environment = ? AND owner_memo_did = ?
                     AND vault_user_id = ? AND status = 'active'""",
                (claims.environment, space_owner, legacy_vault_user_id),
            ).fetchall()
        else:
            active_spaces = db.execute(
                """SELECT space_id, client_space_key FROM gateway_agent_spaces
                   WHERE environment = ? AND vault_user_id = ? AND status = 'active'""",
                (claims.environment, legacy_vault_user_id),
            ).fetchall()
        legacy_key = f"legacy:{legacy_vault_user_id}"
        for sp in active_spaces:
            sid = str(sp["space_id"])
            archived_space_ids.append(sid)
            if str(sp["client_space_key"]) == legacy_key:
                archived_space_id = sid
            db.execute(
                """UPDATE gateway_agent_spaces
                   SET status = 'archived', revision = revision + 1, updated_at = ?
                   WHERE space_id = ?""",
                (now_iso, sid),
            )
        if archived_space_id is None and archived_space_ids:
            archived_space_id = archived_space_ids[0]
        db.execute(
            """UPDATE gateway_account_links
               SET archived_space_ids_json = ?
               WHERE link_id = ?""",
            (
                json.dumps(archived_space_ids, separators=(",", ":")),
                str(row["link_id"]),
            ),
        )

        # 解除关联时可逆恢复 vault_memo_did_links 指针，绝不删除任何历史业务数据
        row_keys = set(row.keys())
        was_rebound = bool(row["tenant_rebound"]) if "tenant_rebound" in row_keys else False
        prev_uid = (
            str(row["previous_vault_user_id"] or "")
            if "previous_vault_user_id" in row_keys
            else ""
        )
        prev_ns = (
            str(row["previous_namespace"] or "")
            if "previous_namespace" in row_keys
            else ""
        )
        binding_restored = False
        if was_rebound and space_owner:
            cur_binding = db.execute(
                """SELECT vault_user_id, namespace FROM vault_memo_did_links
                   WHERE environment = ? AND memo_did = ?""",
                (claims.environment, space_owner),
            ).fetchone()
            if cur_binding is not None and str(cur_binding["vault_user_id"]) == legacy_vault_user_id:
                if prev_uid and prev_ns:
                    db.execute(
                        """UPDATE vault_memo_did_links
                           SET vault_user_id = ?, namespace = ?, updated_at = ?
                           WHERE environment = ? AND memo_did = ?""",
                        (prev_uid, prev_ns, now_iso, claims.environment, space_owner),
                    )
                    binding_restored = True
                else:
                    db.execute(
                        """DELETE FROM vault_memo_did_links
                           WHERE environment = ? AND memo_did = ? AND vault_user_id = ?""",
                        (claims.environment, space_owner, legacy_vault_user_id),
                    )
                    binding_restored = True

        fresh = db.execute(
            "SELECT * FROM gateway_account_links WHERE link_id = ?",
            (str(row["link_id"]),),
        ).fetchone()

    assert fresh is not None
    pre_counts = _loads_counts(fresh["pre_link_counts_json"])
    post_counts = _loads_counts(fresh["post_link_counts_json"])
    result = _serialize_link(fresh)
    result.update(
        {
            "action": "unlinked",
            "historical_data_deleted": False,
            "archived_space_id": archived_space_id,
            "archived_space_ids": archived_space_ids,
            "binding_restored": binding_restored,
            "after_unlink_counts": after_unlink_counts,
            "counts_preserved": (
                after_unlink_counts == pre_counts == post_counts
            ),
            "pre_link_counts": pre_counts,
            "post_link_counts": post_counts,
        }
    )
    return result, _meter_events(claims, "account.link.unlink")


def op_account_link_status(
    store: GatewayIntegrationStore,
    claims: DelegationClaims,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """查询当前 Gateway 账号的历史账号关联状态与数据核对快照。"""
    inp = _parse_input(AccountLinkStatusInput, payload, claims.request_id)
    gateway_account_id = _gateway_account_id(claims)
    clauses = ["gateway_account_id = ?"]
    params: list[Any] = [gateway_account_id]
    if inp.link_id:
        clauses.append("link_id = ?")
        params.append(inp.link_id)
    if inp.legacy_vault_user_id:
        clauses.append("legacy_vault_user_id = ?")
        params.append(inp.legacy_vault_user_id)
    if inp.status is not None:
        clauses.append("status = ?")
        params.append(inp.status)

    root_store = store.root_store
    with root_store.connect() as db:
        ensure_account_link_tables(db)
        db.commit()
        rows = db.execute(
            "SELECT * FROM gateway_account_links WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at DESC, link_id DESC",
            params,
        ).fetchall()
    items = [_serialize_link(r) for r in rows]
    result = {
        "gateway_account_id": gateway_account_id,
        "items": items,
        "count": len(items),
    }
    return result, _meter_events(claims, "account.link.status")


def _match_verified_vault_users(
    db: sqlite3.Connection,
    *,
    verified_wallet: str,
    verified_email: str,
) -> dict[str, set[str]]:
    """按 RS256 已验证钱包/邮箱匹配真实独立 Vault 用户（排除 memo_did: 合成占位账号）。"""
    matched_reasons: dict[str, set[str]] = {}
    if not verified_wallet and not verified_email:
        return matched_reasons
    tables = {
        str(r["name"])
        for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    if verified_wallet:
        if "vault_identity_links" in tables:
            rows = db.execute(
                """SELECT user_id FROM vault_identity_links
                   WHERE identity_type = 'wallet' AND identity_scope = 'global'
                     AND LOWER(identity_value) = ?""",
                (verified_wallet,),
            ).fetchall()
            for row in rows:
                matched_reasons.setdefault(str(row["user_id"]), set()).add(
                    "verified_wallet"
                )
        if "vault_registration_payments" in tables:
            rows = db.execute(
                """SELECT user_id FROM vault_registration_payments
                   WHERE LOWER(active_payer) = ? AND user_id IS NOT NULL""",
                (verified_wallet,),
            ).fetchall()
            for row in rows:
                matched_reasons.setdefault(str(row["user_id"]), set()).add(
                    "verified_wallet"
                )
    if verified_email:
        if "vault_identity_links" in tables:
            rows = db.execute(
                """SELECT user_id FROM vault_identity_links
                   WHERE identity_type = 'verified_email' AND identity_scope = 'global'
                     AND LOWER(identity_value) = ?""",
                (verified_email,),
            ).fetchall()
            for row in rows:
                matched_reasons.setdefault(str(row["user_id"]), set()).add(
                    "verified_email"
                )
        rows = db.execute(
            """SELECT id FROM vault_email_users
               WHERE LOWER(email) = ? AND email NOT LIKE 'memo_did:%'""",
            (verified_email,),
        ).fetchall()
        for row in rows:
            matched_reasons.setdefault(str(row["id"]), set()).add("verified_email")
    # 过滤掉不存在或属于 Gateway 合成占位账号的记录
    filtered: dict[str, set[str]] = {}
    for user_id, reasons in matched_reasons.items():
        user_row = db.execute(
            "SELECT id, email FROM vault_email_users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if user_row is None:
            continue
        if str(user_row["email"] or "").startswith("memo_did:"):
            continue
        filtered[user_id] = reasons
    return filtered


def _read_tenant_project_ids(tenant_db_path: Path | str) -> list[str]:
    """只读读取租户库中现有 project_spaces 的 project_id 列表。"""
    path = Path(tenant_db_path)
    if not path.is_file():
        return []
    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "project_spaces" not in tables:
            return []
        rows = conn.execute(
            "SELECT project_id FROM project_spaces ORDER BY created_at ASC, project_id ASC"
        ).fetchall()
        return [str(r["project_id"]) for r in rows if r["project_id"]]
    finally:
        conn.close()


def _is_auto_sync_blocked_by_account_link(
    db: sqlite3.Connection,
    *,
    gateway_account_id: str,
    target_user_id: str,
) -> bool:
    """尊重内部迁移接口的显式解除关联（unlinked）与冲突（conflict）状态。"""
    other_active = db.execute(
        """SELECT 1 FROM gateway_account_links
           WHERE legacy_vault_user_id = ?
             AND gateway_account_id != ?
             AND status IN ('pending', 'linked', 'conflict')
           LIMIT 1""",
        (target_user_id, gateway_account_id),
    ).fetchone()
    if other_active is not None:
        return True
    self_blocked = db.execute(
        """SELECT 1 FROM gateway_account_links
           WHERE legacy_vault_user_id = ?
             AND gateway_account_id = ?
             AND status IN ('unlinked', 'conflict')
           ORDER BY created_at DESC, link_id DESC
           LIMIT 1""",
        (target_user_id, gateway_account_id),
    ).fetchone()
    if self_blocked is None:
        return False
    # 若该账号之后又显式重新关联为 linked，则不再视为阻塞
    latest = db.execute(
        """SELECT status FROM gateway_account_links
           WHERE legacy_vault_user_id = ?
             AND gateway_account_id = ?
           ORDER BY created_at DESC, link_id DESC
           LIMIT 1""",
        (target_user_id, gateway_account_id),
    ).fetchone()
    return latest is not None and str(latest["status"]) in {"unlinked", "conflict"}


def resolve_or_sync_unified_link(
    store: GatewayIntegrationStore,
    claims: DelegationClaims,
    *,
    owner_did: str,
    account_id: str | None = None,
    ensure_legacy_space: bool = True,
) -> dict[str, Any] | None:
    """统一登录自动识别并复用现有独立 Vault namespace（绝不自动合并双边有数据租户）。

    仅接受 RS256 委托 JWT 中经验证的 verified_wallet / verified_email 声明。
    """
    clean_acc = (account_id or claims.account_id or "").strip()
    if clean_acc and not owner_did.startswith("did:memo:account:"):
        upgraded = store.upgrade_account_to_memo_did(
            claims.environment, clean_acc, owner_did
        )
        if upgraded is not None and str(upgraded.get("status") or "") != "active":
            return upgraded

    verified_wallet = (claims.verified_wallet or "").strip().lower()
    verified_email = (claims.verified_email or "").strip().lower()
    can_match_verified = claims.actor_type in {"memo", "app"} and bool(
        verified_wallet or verified_email
    )
    gateway_account_id = clean_acc or owner_did
    now_iso = utc_now_rfc3339()

    with store.root_store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        ensure_account_link_tables(db)

        existing_row = db.execute(
            """SELECT environment, memo_did, vault_user_id, namespace,
                      oidc_iss, oidc_sub, account_id, status, created_at, updated_at
               FROM vault_memo_did_links
               WHERE environment = ? AND memo_did = ?""",
            (claims.environment, owner_did),
        ).fetchone()
        existing = dict(existing_row) if existing_row is not None else None

        if existing is not None and str(existing.get("status") or "active") != "active":
            return existing

        if existing is not None and clean_acc and not existing.get("account_id"):
            db.execute(
                """UPDATE vault_memo_did_links
                   SET account_id = ?, updated_at = ?
                   WHERE environment = ? AND memo_did = ?""",
                (clean_acc, now_iso, claims.environment, owner_did),
            )
            existing["account_id"] = clean_acc

        def _maybe_ensure_legacy_space(target_user_id: str, target_namespace: str) -> None:
            if not ensure_legacy_space:
                return
            if _is_auto_sync_blocked_by_account_link(
                db,
                gateway_account_id=gateway_account_id,
                target_user_id=target_user_id,
            ):
                return
            active_legacy = db.execute(
                """SELECT space_id FROM gateway_agent_spaces
                   WHERE environment = ? AND owner_memo_did = ?
                     AND client_space_key = ? AND status = 'active'""",
                (claims.environment, owner_did, f"legacy:{target_user_id}"),
            ).fetchone()
            if active_legacy is not None:
                return
            # 仅当没有活跃 legacy 空间、且该独立租户已存在项目或业务数据时才物化空间视图
            archived_legacy = db.execute(
                """SELECT space_id FROM gateway_agent_spaces
                   WHERE environment = ? AND owner_memo_did = ?
                     AND client_space_key = ? AND status != 'active'""",
                (claims.environment, owner_did, f"legacy:{target_user_id}"),
            ).fetchone()
            if archived_legacy is not None:
                return
            tenant_path = _canonical_tenant_path(store.root_store, target_namespace)
            if not _tenant_has_business_data(tenant_path):
                return
            project_ids = _read_tenant_project_ids(tenant_path)
            user_row = db.execute(
                "SELECT display_name FROM vault_email_users WHERE id = ?",
                (target_user_id,),
            ).fetchone()
            label = (
                str(user_row["display_name"]).strip()
                if user_row is not None and user_row["display_name"]
                else ""
            )
            display_name = (
                f"{label} · Vault"
                if label and not label.startswith("did:memo:")
                else "Vault Space"
            )
            _upsert_linked_space(
                db,
                environment=claims.environment,
                owner_memo_did=owner_did,
                legacy_vault_user_id=target_user_id,
                legacy_namespace=target_namespace,
                project_ids=project_ids,
                display_name=display_name,
                description="Auto-synced Vault space via unified identity.",
                now_iso=now_iso,
            )

        if not can_match_verified:
            return existing

        matched = _match_verified_vault_users(
            db, verified_wallet=verified_wallet, verified_email=verified_email
        )
        matched_ids = sorted(matched.keys())

        if existing is not None:
            current_uid = str(existing["vault_user_id"])
            current_ns = str(existing["namespace"])
            if current_uid in matched_ids:
                _maybe_ensure_legacy_space(current_uid, current_ns)
                return existing
            if len(matched_ids) != 1:
                return existing
            target_uid = matched_ids[0]
            if _is_auto_sync_blocked_by_account_link(
                db, gateway_account_id=gateway_account_id, target_user_id=target_uid
            ):
                return existing
            if (
                _find_active_memo_did_binding_conflict(
                    db,
                    environment=claims.environment,
                    legacy_vault_user_id=target_uid,
                    allowed_owner_did=owner_did,
                    account_id=clean_acc or None,
                )
                is not None
            ):
                return existing
            # 只有当前 Gateway 占位租户完全为空（零业务数据且零活跃空间）时才无损复用目标 namespace
            current_spaces = db.execute(
                """SELECT 1 FROM gateway_agent_spaces
                   WHERE environment = ? AND owner_memo_did = ?
                     AND vault_user_id = ? AND status = 'active'
                   LIMIT 1""",
                (claims.environment, owner_did, current_uid),
            ).fetchone()
            if current_spaces is not None:
                return existing
            current_path = _canonical_tenant_path(store.root_store, current_ns)
            if _tenant_has_business_data(current_path):
                return existing
            space_row = db.execute(
                "SELECT namespace FROM vault_user_spaces WHERE user_id = ?",
                (target_uid,),
            ).fetchone()
            if space_row is None or not str(space_row["namespace"] or "").strip():
                return existing
            target_ns = str(space_row["namespace"])
            db.execute(
                """UPDATE vault_memo_did_links
                   SET vault_user_id = ?, namespace = ?, account_id = ?, updated_at = ?
                   WHERE environment = ? AND memo_did = ?""",
                (
                    target_uid,
                    target_ns,
                    clean_acc or str(existing.get("account_id") or ""),
                    now_iso,
                    claims.environment,
                    owner_did,
                ),
            )
            _maybe_ensure_legacy_space(target_uid, target_ns)
            rebound = dict(existing)
            rebound["vault_user_id"] = target_uid
            rebound["namespace"] = target_ns
            if clean_acc:
                rebound["account_id"] = clean_acc
            rebound["updated_at"] = now_iso
            return rebound

        # 尚无 vault_memo_did_links 记录：仅在唯一命中且无阻塞/冲突时复用现有独立 Vault 租户
        if len(matched_ids) != 1:
            return None
        target_uid = matched_ids[0]
        if _is_auto_sync_blocked_by_account_link(
            db, gateway_account_id=gateway_account_id, target_user_id=target_uid
        ):
            return None
        if (
            _find_active_memo_did_binding_conflict(
                db,
                environment=claims.environment,
                legacy_vault_user_id=target_uid,
                allowed_owner_did=owner_did,
                account_id=clean_acc or None,
            )
            is not None
        ):
            return None
        space_row = db.execute(
            "SELECT namespace FROM vault_user_spaces WHERE user_id = ?",
            (target_uid,),
        ).fetchone()
        if space_row is None or not str(space_row["namespace"] or "").strip():
            return None
        target_ns = str(space_row["namespace"])
        db.execute(
            """INSERT OR IGNORE INTO vault_memo_did_links
               (environment, memo_did, vault_user_id, namespace, account_id, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'active', ?, ?)""",
            (
                claims.environment,
                owner_did,
                target_uid,
                target_ns,
                clean_acc,
                now_iso,
                now_iso,
            ),
        )
        _maybe_ensure_legacy_space(target_uid, target_ns)
        linked = db.execute(
            """SELECT environment, memo_did, vault_user_id, namespace,
                      oidc_iss, oidc_sub, account_id, status, created_at, updated_at
               FROM vault_memo_did_links
               WHERE environment = ? AND memo_did = ?""",
            (claims.environment, owner_did),
        ).fetchone()
        return dict(linked) if linked is not None else None


def op_account_link_discover(
    store: GatewayIntegrationStore,
    claims: DelegationClaims,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """基于 RS256 委托 JWT 中经验证的身份声明安全发现待关联历史 Vault 账号。

    严格禁止客户端传入任意钱包或邮箱查询用户；确认前绝不返回项目、记忆或采集内容。
    """
    _parse_input(AccountLinkDiscoverInput, payload, claims.request_id)
    gateway_account_id = _gateway_account_id(claims)
    owner_memo_did = _owner_memo_did(claims)
    space_owner_did = _space_owner_memo_did(claims, owner_memo_did)

    verified_wallet = (claims.verified_wallet or "").strip().lower()
    verified_email = (claims.verified_email or "").strip().lower()
    if not verified_wallet and not verified_email:
        return (
            {
                "gateway_account_id": gateway_account_id,
                "has_candidate": False,
                "candidate_count": 0,
                "candidates": [],
                "requires_holder_confirmation": True,
                "auto_linked": False,
                "reason": "NO_VERIFIED_IDENTITY_CLAIMS",
            },
            _meter_events(claims, "account.link.discover"),
        )

    root_store = store.root_store
    with root_store.connect() as db:
        ensure_account_link_tables(db)
        db.commit()
        matched_reasons = _match_verified_vault_users(
            db, verified_wallet=verified_wallet, verified_email=verified_email
        )

        candidates: list[dict[str, Any]] = []
        for user_id in sorted(matched_reasons):
            user_row = db.execute(
                "SELECT id, password_hash FROM vault_email_users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if user_row is None:
                continue
            pw_hash = str(user_row["password_hash"] or "")
            methods = ["legacy_session_approval"]
            if pw_hash.startswith("scrypt$"):
                methods.insert(0, "legacy_password")

            link_row = db.execute(
                """SELECT status, gateway_account_id FROM gateway_account_links
                   WHERE legacy_vault_user_id = ?
                     AND status IN ('linked', 'pending')
                   ORDER BY CASE WHEN status = 'linked' THEN 0 ELSE 1 END,
                            created_at DESC, link_id DESC
                   LIMIT 1""",
                (user_id,),
            ).fetchone()
            already_linked = False
            conflict = False
            status = "unlinked"
            if link_row is not None:
                status = str(link_row["status"])
                if str(link_row["gateway_account_id"]) == gateway_account_id:
                    already_linked = status == "linked"
                else:
                    conflict = True
            else:
                binding_conflict = _find_active_memo_did_binding_conflict(
                    db,
                    environment=claims.environment,
                    legacy_vault_user_id=user_id,
                    allowed_owner_did=space_owner_did,
                    account_id=claims.account_id,
                )
                if binding_conflict is not None:
                    conflict = True
                    status = "conflict"

            candidates.append(
                {
                    "legacy_vault_user_id": user_id,
                    "matched_by": sorted(matched_reasons[user_id]),
                    "status": status,
                    "already_linked": already_linked,
                    "conflict": conflict,
                    "verification_methods": methods,
                }
            )

    return (
        {
            "gateway_account_id": gateway_account_id,
            "has_candidate": bool(candidates),
            "candidate_count": len(candidates),
            "candidates": candidates,
            "requires_holder_confirmation": True,
            "auto_linked": False,
        },
        _meter_events(claims, "account.link.discover"),
    )
