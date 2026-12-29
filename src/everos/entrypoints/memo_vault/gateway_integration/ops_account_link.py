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
    confirmation_code TEXT NOT NULL,
    expires_at REAL NOT NULL,
    consumed_at TEXT,
    created_at TEXT NOT NULL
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
    confirmation_code: IdStr
    holder_confirmed: bool = False


class AccountLinkUnlinkInput(StrictModel):
    link_id: IdStr | None = None
    legacy_vault_user_id: IdStr | None = None


class AccountLinkStatusInput(StrictModel):
    link_id: IdStr | None = None
    legacy_vault_user_id: IdStr | None = None
    status: Literal["pending", "linked", "unlinked", "conflict"] | None = None


# --- 基础工具 ---


def ensure_account_link_tables(conn: sqlite3.Connection) -> None:
    """在根库增量创建账号关联与确认令牌表（幂等，不提交事务）。"""
    for statement in _ACCOUNT_LINK_SCHEMA.split(";"):
        stmt = statement.strip()
        if stmt:
            conn.execute(stmt)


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
    pre = _loads_counts(row["pre_link_counts_json"])
    raw_post = row["post_link_counts_json"]
    post = _loads_counts(raw_post) if raw_post else None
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
        "created_at": str(row["created_at"]),
        "confirmed_at": str(row["confirmed_at"])
        if row["confirmed_at"] is not None
        else None,
        "unlinked_at": str(row["unlinked_at"])
        if row["unlinked_at"] is not None
        else None,
    }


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
    confirmation_code = f"{secrets.randbelow(1_000_000):06d}"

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
                confirmation_code,
                expires_at,
                now_iso,
            ),
        )

    result = {
        "challenge_id": challenge_id,
        "confirmation_code": confirmation_code,
        "gateway_account_id": gateway_account_id,
        "owner_memo_did": owner_memo_did,
        "legacy_vault_user_id": inp.legacy_vault_user_id,
        "status": "pending",
        "conflict": False,
        "holder_confirmation_required": True,
        "pre_link_counts": pre_counts,
        "expires_at": _iso_from_epoch(expires_at),
        "expires_in_seconds": CHALLENGE_TTL_SECONDS,
    }
    return result, _meter_events(claims, "account.link.preview")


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
        if not hmac.compare_digest(
            str(challenge["confirmation_code"]), inp.confirmation_code
        ):
            raise GatewayContractError(
                status_code=403,
                code="ACCOUNT_LINK_CODE_MISMATCH",
                message="Account link confirmation_code does not match.",
                request_id=claims.request_id,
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

        db.execute(
            """UPDATE gateway_account_link_challenges
               SET consumed_at = ? WHERE challenge_id = ?""",
            (now_iso, inp.challenge_id),
        )
        db.execute(
            """UPDATE gateway_account_links
               SET status = 'linked', owner_memo_did = ?,
                   post_link_counts_json = ?, confirmed_at = ?
               WHERE link_id = ?""",
            (
                owner_memo_did if owner_memo_did is not None else link["owner_memo_did"],
                _dumps_counts(post_counts),
                now_iso,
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
