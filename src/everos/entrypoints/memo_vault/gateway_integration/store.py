"""Gateway 接入适配层的 SQLite 持久化仓储（根库增量表）。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from ..storage import VaultStore
from .canonical import sha256_hex, utc_now_rfc3339

_GATEWAY_SCHEMA = """
CREATE TABLE IF NOT EXISTS vault_memo_did_links (
    environment TEXT NOT NULL,
    memo_did TEXT NOT NULL,
    vault_user_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    oidc_iss TEXT NOT NULL DEFAULT '',
    oidc_sub TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(environment, memo_did)
);
CREATE INDEX IF NOT EXISTS ix_vault_memo_did_links_user
    ON vault_memo_did_links(vault_user_id);

CREATE TABLE IF NOT EXISTS gateway_agent_spaces (
    space_id TEXT PRIMARY KEY,
    environment TEXT NOT NULL,
    owner_memo_did TEXT NOT NULL,
    vault_user_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    client_space_key TEXT NOT NULL,
    platform TEXT NOT NULL,
    display_name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    agent_did TEXT,
    root_project_id TEXT NOT NULL,
    project_ids_json TEXT NOT NULL DEFAULT '[]',
    revision INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(environment, owner_memo_did, client_space_key)
);
CREATE INDEX IF NOT EXISTS ix_gateway_agent_spaces_owner
    ON gateway_agent_spaces(environment, owner_memo_did, updated_at DESC);

CREATE TABLE IF NOT EXISTS gateway_jti_replay (
    jti TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_gateway_jti_replay_exp
    ON gateway_jti_replay(expires_at);

CREATE TABLE IF NOT EXISTS gateway_requests (
    request_id TEXT PRIMARY KEY,
    environment TEXT NOT NULL,
    parent_request_id TEXT,
    operation_id TEXT NOT NULL,
    actor_json TEXT NOT NULL,
    resource_json TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    provider_request_id TEXT NOT NULL,
    execution_status TEXT NOT NULL,
    http_status INTEGER NOT NULL DEFAULT 200,
    job_id TEXT,
    receipt_id TEXT,
    receipt_revision INTEGER,
    delivery_id TEXT,
    delivery_state TEXT,
    result_ref TEXT,
    result_json TEXT,
    result_blob_path TEXT,
    result_filename TEXT,
    result_media_type TEXT,
    content_sha256 TEXT,
    byte_length TEXT,
    billing_mode TEXT NOT NULL DEFAULT 'free',
    quote_id TEXT,
    order_id TEXT,
    authorization_id TEXT,
    error_json TEXT,
    retryable INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gateway_receipts (
    receipt_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    provider_request_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    operation_id TEXT NOT NULL,
    execution_status TEXT NOT NULL,
    delivery_json TEXT,
    usage_complete INTEGER NOT NULL DEFAULT 1,
    occurred_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gateway_receipt_revisions (
    receipt_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    receipt_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(receipt_id, revision)
);

CREATE TABLE IF NOT EXISTS gateway_meter_events (
    id TEXT PRIMARY KEY,
    receipt_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    meter_event_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    metric TEXT NOT NULL,
    unit TEXT NOT NULL,
    quantity TEXT NOT NULL,
    measurement TEXT NOT NULL,
    source TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    superseded_by TEXT,
    UNIQUE(request_id, meter_event_id)
);

CREATE TABLE IF NOT EXISTS gateway_event_outbox (
    event_id TEXT PRIMARY KEY,
    request_id TEXT,
    sequence INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    retry_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    acked_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_gateway_event_outbox_pending
    ON gateway_event_outbox(status, next_retry_at);

CREATE TABLE IF NOT EXISTS gateway_stream_events (
    request_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    PRIMARY KEY(request_id, sequence)
);

CREATE TABLE IF NOT EXISTS gateway_settlement_links (
    gateway_settlement_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    target_request_id TEXT NOT NULL,
    provider_settlement_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
"""


class GatewayIntegrationStore:
    """封装 Gateway 适配层对根库 SQLite 的原子读写。"""

    def __init__(self, root_store: VaultStore) -> None:
        self.root_store = root_store

    def initialize(self) -> None:
        with self.root_store.connect() as db:
            db.executescript(_GATEWAY_SCHEMA)
            cols = {
                str(r["name"])
                for r in db.execute("PRAGMA table_info(gateway_requests)").fetchall()
            }
            if "result_blob_path" not in cols:
                db.execute(
                    "ALTER TABLE gateway_requests ADD COLUMN result_blob_path TEXT"
                )
            if "result_filename" not in cols:
                db.execute(
                    "ALTER TABLE gateway_requests ADD COLUMN result_filename TEXT"
                )
            link_cols = {
                str(r["name"])
                for r in db.execute(
                    "PRAGMA table_info(vault_memo_did_links)"
                ).fetchall()
            }
            if "account_id" not in link_cols:
                db.execute(
                    "ALTER TABLE vault_memo_did_links ADD COLUMN account_id TEXT NOT NULL DEFAULT ''"
                )
            db.execute(
                """CREATE INDEX IF NOT EXISTS ix_vault_memo_did_links_account
                   ON vault_memo_did_links(environment, account_id)"""
            )

    # --- JTI 防重放 ---

    def consume_jti(self, jti: str, expires_at: int, now_ts: int) -> bool:
        """原子登记 JTI；若该 JTI 已使用返回 False。"""
        now_iso = utc_now_rfc3339()
        with self.root_store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM gateway_jti_replay WHERE expires_at < ?", (now_ts - 60,)
            )
            try:
                db.execute(
                    """INSERT INTO gateway_jti_replay (jti, expires_at, recorded_at)
                       VALUES (?, ?, ?)""",
                    (jti, expires_at, now_iso),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    # --- MEMO DID 与无 DID 账号（account_id）租户映射 ---

    def get_memo_did_link(
        self, environment: str, memo_did: str
    ) -> dict[str, Any] | None:
        with self.root_store.connect() as db:
            row = db.execute(
                """SELECT environment, memo_did, vault_user_id, namespace,
                          oidc_iss, oidc_sub, account_id, status, created_at, updated_at
                   FROM vault_memo_did_links
                   WHERE environment = ? AND memo_did = ?""",
                (environment, memo_did),
            ).fetchone()
        return dict(row) if row is not None else None

    def upgrade_account_to_memo_did(
        self, environment: str, account_id: str, memo_did: str
    ) -> dict[str, Any] | None:
        """当原型流程中先按 account_id 建空间的用户后续创建真实 MEMO DID 时，无损迁移归属到同一租户库。"""
        clean_acc = (account_id or "").strip()
        if not clean_acc or not memo_did or memo_did.startswith("did:memo:account:"):
            return None
        now_iso = utc_now_rfc3339()
        synthetic_did = f"did:memo:account:{clean_acc}"
        with self.root_store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing_did = db.execute(
                """SELECT environment, memo_did, vault_user_id, namespace,
                          oidc_iss, oidc_sub, account_id, status, created_at, updated_at
                   FROM vault_memo_did_links
                   WHERE environment = ? AND memo_did = ?""",
                (environment, memo_did),
            ).fetchone()
            existing_acc = db.execute(
                """SELECT environment, memo_did, vault_user_id, namespace,
                          oidc_iss, oidc_sub, account_id, status, created_at, updated_at
                   FROM vault_memo_did_links
                   WHERE environment = ? AND (account_id = ? OR memo_did = ?)
                   ORDER BY created_at ASC LIMIT 1""",
                (environment, clean_acc, synthetic_did),
            ).fetchone()
            if existing_did is not None:
                if not existing_did["account_id"]:
                    db.execute(
                        """UPDATE vault_memo_did_links
                           SET account_id = ?, updated_at = ?
                           WHERE environment = ? AND memo_did = ?""",
                        (clean_acc, now_iso, environment, memo_did),
                    )
                return dict(existing_did)
            if existing_acc is None:
                return None

            vault_user_id = str(existing_acc["vault_user_id"])
            namespace = str(existing_acc["namespace"])
            db.execute(
                """INSERT OR IGNORE INTO vault_memo_did_links
                   (environment, memo_did, vault_user_id, namespace, account_id, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 'active', ?, ?)""",
                (
                    environment,
                    memo_did,
                    vault_user_id,
                    namespace,
                    clean_acc,
                    now_iso,
                    now_iso,
                ),
            )
            # 将该账号在未建 MEMO DID 前创建的空间无缝归属到新 MEMO DID
            old_spaces = db.execute(
                """SELECT space_id, client_space_key FROM gateway_agent_spaces
                   WHERE environment = ? AND owner_memo_did = ? AND vault_user_id = ?""",
                (environment, synthetic_did, vault_user_id),
            ).fetchall()
            for sp in old_spaces:
                conflict = db.execute(
                    """SELECT 1 FROM gateway_agent_spaces
                       WHERE environment = ? AND owner_memo_did = ? AND client_space_key = ?""",
                    (environment, memo_did, sp["client_space_key"]),
                ).fetchone()
                if conflict is None:
                    db.execute(
                        """UPDATE gateway_agent_spaces
                           SET owner_memo_did = ?, updated_at = ?
                           WHERE space_id = ?""",
                        (memo_did, now_iso, sp["space_id"]),
                    )
            upgraded = db.execute(
                """SELECT environment, memo_did, vault_user_id, namespace,
                          oidc_iss, oidc_sub, account_id, status, created_at, updated_at
                   FROM vault_memo_did_links
                   WHERE environment = ? AND memo_did = ?""",
                (environment, memo_did),
            ).fetchone()
            return dict(upgraded) if upgraded is not None else None

    def ensure_memo_did_link(
        self, environment: str, memo_did: str, *, account_id: str | None = None
    ) -> dict[str, Any]:
        """按 (environment, memo_did) 或原型 account_id 唯一解析或创建独立 Vault 租户空间（绝不按邮箱/钱包合并）。"""
        clean_acc = (account_id or "").strip()
        if clean_acc and not memo_did.startswith("did:memo:account:"):
            upgraded = self.upgrade_account_to_memo_did(
                environment, clean_acc, memo_did
            )
            if upgraded is not None:
                return upgraded

        now_iso = utc_now_rfc3339()
        with self.root_store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                """SELECT environment, memo_did, vault_user_id, namespace,
                          oidc_iss, oidc_sub, account_id, status, created_at, updated_at
                   FROM vault_memo_did_links
                   WHERE environment = ? AND memo_did = ?""",
                (environment, memo_did),
            ).fetchone()
            if existing is not None:
                if clean_acc and not existing["account_id"]:
                    db.execute(
                        """UPDATE vault_memo_did_links
                           SET account_id = ?, updated_at = ?
                           WHERE environment = ? AND memo_did = ?""",
                        (clean_acc, now_iso, environment, memo_did),
                    )
                    res = dict(existing)
                    res["account_id"] = clean_acc
                    return res
                return dict(existing)

            vault_user_id = f"usr_{uuid.uuid4().hex[:16]}"
            namespace = uuid.uuid4().hex
            synthetic_email = (
                f"memo_did:{environment}:{sha256_hex(memo_did.encode('utf-8'))[:24]}"
            )
            display_name = memo_did[-24:] if len(memo_did) > 24 else memo_did
            db.execute(
                """INSERT INTO vault_email_users
                   (id, email, password_hash, display_name, created_at, last_login_at)
                   VALUES (?, ?, '!gateway_did', ?, ?, ?)""",
                (vault_user_id, synthetic_email, display_name, now_iso, now_iso),
            )
            db.execute(
                "INSERT INTO vault_user_spaces (user_id, namespace) VALUES (?, ?)",
                (vault_user_id, namespace),
            )
            db.execute(
                """INSERT INTO vault_memo_did_links
                   (environment, memo_did, vault_user_id, namespace, account_id, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 'active', ?, ?)""",
                (
                    environment,
                    memo_did,
                    vault_user_id,
                    namespace,
                    clean_acc,
                    now_iso,
                    now_iso,
                ),
            )
            return {
                "environment": environment,
                "memo_did": memo_did,
                "vault_user_id": vault_user_id,
                "namespace": namespace,
                "oidc_iss": "",
                "oidc_sub": "",
                "account_id": clean_acc,
                "status": "active",
                "created_at": now_iso,
                "updated_at": now_iso,
            }

    # --- Agent 记忆空间（Space） ---

    @staticmethod
    def _row_to_space(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        project_ids = json.loads(d.pop("project_ids_json", "[]") or "[]")
        return {
            "space_id": str(d["space_id"]),
            "owner_memo_did": str(d["owner_memo_did"]),
            "client_space_key": str(d["client_space_key"]),
            "platform": str(d["platform"]),
            "display_name": str(d["display_name"]),
            "description": str(d["description"]),
            "agent_did": str(d["agent_did"]) if d["agent_did"] is not None else None,
            "project_ids": [str(pid) for pid in project_ids],
            "revision": int(d["revision"]),
            "status": str(d["status"]),
            "created_at": str(d["created_at"]),
            "updated_at": str(d["updated_at"]),
            # 内部元数据，对外序列化前剔除
            "_vault_user_id": str(d["vault_user_id"]),
            "_namespace": str(d["namespace"]),
            "_root_project_id": str(d["root_project_id"]),
        }

    def get_space(self, environment: str, space_id: str) -> dict[str, Any] | None:
        with self.root_store.connect() as db:
            row = db.execute(
                """SELECT * FROM gateway_agent_spaces
                   WHERE environment = ? AND space_id = ?""",
                (environment, space_id),
            ).fetchone()
        return self._row_to_space(row) if row is not None else None

    def get_space_by_key(
        self, environment: str, owner_memo_did: str, client_space_key: str
    ) -> dict[str, Any] | None:
        with self.root_store.connect() as db:
            row = db.execute(
                """SELECT * FROM gateway_agent_spaces
                   WHERE environment = ? AND owner_memo_did = ? AND client_space_key = ?""",
                (environment, owner_memo_did, client_space_key),
            ).fetchone()
        return self._row_to_space(row) if row is not None else None

    def list_spaces(
        self,
        *,
        environment: str,
        owner_memo_did: str,
        platform: str | None = None,
        agent_did: str | None = None,
        status: str = "active",
    ) -> list[dict[str, Any]]:
        clauses = ["environment = ?", "owner_memo_did = ?", "status = ?"]
        params: list[Any] = [environment, owner_memo_did, status]
        if platform is not None:
            clauses.append("platform = ?")
            params.append(platform)
        if agent_did is not None:
            clauses.append("agent_did = ?")
            params.append(agent_did)
        query = (
            "SELECT * FROM gateway_agent_spaces WHERE "
            + " AND ".join(clauses)
            + " ORDER BY updated_at DESC, space_id DESC"
        )
        with self.root_store.connect() as db:
            rows = db.execute(query, params).fetchall()
        return [self._row_to_space(r) for r in rows]

    def create_space(
        self,
        *,
        environment: str,
        owner_memo_did: str,
        vault_user_id: str,
        namespace: str,
        client_space_key: str,
        platform: str,
        display_name: str,
        description: str,
        agent_did: str | None,
        root_project_id: str,
    ) -> dict[str, Any]:
        now_iso = utc_now_rfc3339()
        slug = (
            "".join(ch if ch.isalnum() else "_" for ch in platform.lower()).strip("_")[
                :16
            ]
            or "space"
        )
        space_id = f"vs_{slug}_{uuid.uuid4().hex[:12]}"
        project_ids_json = json.dumps([root_project_id], separators=(",", ":"))
        with self.root_store.connect() as db:
            db.execute(
                """INSERT INTO gateway_agent_spaces
                   (space_id, environment, owner_memo_did, vault_user_id, namespace,
                    client_space_key, platform, display_name, description, agent_did,
                    root_project_id, project_ids_json, revision, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'active', ?, ?)""",
                (
                    space_id,
                    environment,
                    owner_memo_did,
                    vault_user_id,
                    namespace,
                    client_space_key,
                    platform,
                    display_name,
                    description,
                    agent_did,
                    root_project_id,
                    project_ids_json,
                    now_iso,
                    now_iso,
                ),
            )
            row = db.execute(
                "SELECT * FROM gateway_agent_spaces WHERE space_id = ?", (space_id,)
            ).fetchone()
        assert row is not None
        return self._row_to_space(row)

    def update_space(
        self,
        *,
        environment: str,
        space_id: str,
        expected_revision: int,
        updates: dict[str, Any],
    ) -> dict[str, Any] | None:
        """基于乐观锁 revision 更新空间；版本不匹配返回 None。"""
        now_iso = utc_now_rfc3339()
        set_parts: list[str] = ["revision = revision + 1", "updated_at = ?"]
        params: list[Any] = [now_iso]
        for field in ("display_name", "description", "agent_did", "status"):
            if field in updates:
                set_parts.append(f"{field} = ?")
                params.append(updates[field])
        params.extend([environment, space_id, expected_revision])
        with self.root_store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute(
                f"""UPDATE gateway_agent_spaces
                    SET {", ".join(set_parts)}
                    WHERE environment = ? AND space_id = ? AND revision = ?""",
                params,
            )
            if cur.rowcount == 0:
                return None
            row = db.execute(
                "SELECT * FROM gateway_agent_spaces WHERE space_id = ?", (space_id,)
            ).fetchone()
        assert row is not None
        return self._row_to_space(row)

    def append_space_project(
        self, environment: str, space_id: str, project_id: str
    ) -> dict[str, Any]:
        now_iso = utc_now_rfc3339()
        with self.root_store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM gateway_agent_spaces WHERE environment = ? AND space_id = ?",
                (environment, space_id),
            ).fetchone()
            if row is None:
                raise KeyError(space_id)
            project_ids = json.loads(row["project_ids_json"] or "[]")
            if project_id not in project_ids:
                project_ids.append(project_id)
                db.execute(
                    """UPDATE gateway_agent_spaces
                       SET project_ids_json = ?, revision = revision + 1, updated_at = ?
                       WHERE environment = ? AND space_id = ?""",
                    (
                        json.dumps(project_ids, separators=(",", ":")),
                        now_iso,
                        environment,
                        space_id,
                    ),
                )
            updated = db.execute(
                "SELECT * FROM gateway_agent_spaces WHERE space_id = ?", (space_id,)
            ).fetchone()
        assert updated is not None
        return self._row_to_space(updated)

    # --- 持久化幂等请求、回执与计量 ---

    def get_request(self, request_id: str) -> dict[str, Any] | None:
        with self.root_store.connect() as db:
            row = db.execute(
                "SELECT * FROM gateway_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def get_receipt(
        self, receipt_id: str, revision: int | None = None
    ) -> dict[str, Any] | None:
        with self.root_store.connect() as db:
            if revision is not None:
                row = db.execute(
                    """SELECT receipt_json FROM gateway_receipt_revisions
                       WHERE receipt_id = ? AND revision = ?""",
                    (receipt_id, revision),
                ).fetchone()
            else:
                row = db.execute(
                    """SELECT receipt_json FROM gateway_receipt_revisions
                       WHERE receipt_id = ?
                       ORDER BY revision DESC LIMIT 1""",
                    (receipt_id,),
                ).fetchone()
        if row is None:
            return None
        return json.loads(str(row["receipt_json"]))

    def save_execution_result(
        self,
        *,
        request_id: str,
        environment: str,
        parent_request_id: str | None,
        operation_id: str,
        actor: dict[str, Any],
        resource: dict[str, Any],
        request_fingerprint: str,
        provider_request_id: str,
        execution_status: str,
        http_status: int,
        job_id: str | None,
        result: Any | None,
        result_blob_path: str | None = None,
        result_filename: str | None = None,
        result_media_type: str | None,
        content_sha256: str | None,
        byte_length: str | None,
        billing: dict[str, Any],
        error: dict[str, Any] | None,
        receipt: dict[str, Any] | None,
    ) -> None:
        now_iso = utc_now_rfc3339()
        delivery = receipt.get("delivery") if isinstance(receipt, dict) else None
        with self.root_store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO gateway_requests
                   (request_id, environment, parent_request_id, operation_id, actor_json,
                    resource_json, request_fingerprint, provider_request_id, execution_status,
                    http_status, job_id, receipt_id, receipt_revision, delivery_id,
                    delivery_state, result_ref, result_json, result_blob_path,
                    result_filename, result_media_type,
                    content_sha256, byte_length, billing_mode, quote_id, order_id,
                    authorization_id, error_json, retryable, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(request_id) DO UPDATE SET
                    execution_status = excluded.execution_status,
                    http_status = excluded.http_status,
                    job_id = excluded.job_id,
                    receipt_id = excluded.receipt_id,
                    receipt_revision = excluded.receipt_revision,
                    delivery_id = excluded.delivery_id,
                    delivery_state = excluded.delivery_state,
                    result_ref = excluded.result_ref,
                    result_json = excluded.result_json,
                    result_blob_path = excluded.result_blob_path,
                    result_filename = excluded.result_filename,
                    result_media_type = excluded.result_media_type,
                    content_sha256 = excluded.content_sha256,
                    byte_length = excluded.byte_length,
                    error_json = excluded.error_json,
                    retryable = excluded.retryable,
                    updated_at = excluded.updated_at""",
                (
                    request_id,
                    environment,
                    parent_request_id,
                    operation_id,
                    json.dumps(actor, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(resource, ensure_ascii=False, separators=(",", ":")),
                    request_fingerprint,
                    provider_request_id,
                    execution_status,
                    http_status,
                    job_id,
                    receipt["receipt_id"] if receipt else None,
                    receipt["revision"] if receipt else None,
                    delivery["delivery_id"] if delivery else None,
                    delivery["state"] if delivery else None,
                    delivery["result_ref"] if delivery else None,
                    json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                    if result is not None
                    else None,
                    result_blob_path,
                    result_filename,
                    result_media_type,
                    content_sha256,
                    byte_length,
                    billing.get("mode", "free"),
                    billing.get("quote_id"),
                    billing.get("order_id"),
                    billing.get("authorization_id"),
                    json.dumps(error, ensure_ascii=False, separators=(",", ":"))
                    if error is not None
                    else None,
                    1 if (error and error.get("retryable")) else 0,
                    now_iso,
                    now_iso,
                ),
            )
            if receipt is not None:
                db.execute(
                    """INSERT INTO gateway_receipts
                       (receipt_id, request_id, provider_request_id, revision, operation_id,
                        execution_status, delivery_json, usage_complete, occurred_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(receipt_id) DO UPDATE SET
                        revision = excluded.revision,
                        execution_status = excluded.execution_status,
                        delivery_json = excluded.delivery_json,
                        usage_complete = excluded.usage_complete,
                        updated_at = excluded.updated_at""",
                    (
                        receipt["receipt_id"],
                        request_id,
                        provider_request_id,
                        receipt["revision"],
                        operation_id,
                        execution_status,
                        json.dumps(delivery, ensure_ascii=False, separators=(",", ":"))
                        if delivery is not None
                        else None,
                        1 if receipt.get("usage_complete", True) else 0,
                        receipt["occurred_at"],
                        now_iso,
                    ),
                )
                db.execute(
                    """INSERT OR REPLACE INTO gateway_receipt_revisions
                       (receipt_id, revision, receipt_json, created_at)
                       VALUES (?, ?, ?, ?)""",
                    (
                        receipt["receipt_id"],
                        receipt["revision"],
                        json.dumps(receipt, ensure_ascii=False, separators=(",", ":")),
                        now_iso,
                    ),
                )
                for ev in receipt.get("usage", []):
                    db.execute(
                        """INSERT OR IGNORE INTO gateway_meter_events
                           (id, receipt_id, request_id, meter_event_id, attempt_id, metric,
                            unit, quantity, measurement, source, observed_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            uuid.uuid4().hex,
                            receipt["receipt_id"],
                            request_id,
                            ev["meter_event_id"],
                            ev["attempt_id"],
                            ev["metric"],
                            ev["unit"],
                            ev["quantity"],
                            ev["measurement"],
                            ev["source"],
                            ev.get("observed_at") or receipt["occurred_at"],
                        ),
                    )

    # --- Outbox 与流事件 ---

    def enqueue_outbox_event(
        self,
        *,
        request_id: str | None,
        event_type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        now_iso = utc_now_rfc3339()
        event_id = f"vev_{uuid.uuid4().hex}"
        with self.root_store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if request_id is not None:
                row = db.execute(
                    "SELECT COALESCE(MAX(sequence), 0) AS max_seq FROM gateway_event_outbox WHERE request_id = ?",
                    (request_id,),
                ).fetchone()
                seq = int(row["max_seq"]) + 1 if row else 1
            else:
                row = db.execute(
                    "SELECT COALESCE(MAX(sequence), 0) AS max_seq FROM gateway_event_outbox WHERE request_id IS NULL"
                ).fetchone()
                seq = int(row["max_seq"]) + 1 if row else 1
            full_payload = {
                "contract_version": "1",
                "event_id": event_id,
                "service_id": "vault",
                "request_id": request_id,
                "sequence": seq,
                "occurred_at": now_iso,
                "type": event_type,
                "data": payload,
            }
            db.execute(
                """INSERT INTO gateway_event_outbox
                   (event_id, request_id, sequence, event_type, payload_json, status,
                    retry_count, next_retry_at, created_at)
                   VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?)""",
                (
                    event_id,
                    request_id,
                    seq,
                    event_type,
                    json.dumps(full_payload, ensure_ascii=False, separators=(",", ":")),
                    now_iso,
                    now_iso,
                ),
            )
        return full_payload

    def list_stream_events(
        self, request_id: str, after_sequence: int = 0
    ) -> list[dict[str, Any]]:
        with self.root_store.connect() as db:
            rows = db.execute(
                """SELECT sequence, event_type, payload_json, occurred_at
                   FROM gateway_stream_events
                   WHERE request_id = ? AND sequence > ?
                   ORDER BY sequence ASC""",
                (request_id, after_sequence),
            ).fetchall()
        return [
            {
                "sequence": int(r["sequence"]),
                "event_type": str(r["event_type"]),
                "payload": json.loads(str(r["payload_json"])),
                "occurred_at": str(r["occurred_at"]),
            }
            for r in rows
        ]
