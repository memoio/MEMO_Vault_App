"""SQLite persistence for Vault grants, admission leases and metadata-only audits."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

from everos.component.utils.datetime import from_iso_format, get_utc_now

_SCHEMA = """
CREATE TABLE IF NOT EXISTS gateway_state (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), paused INTEGER NOT NULL DEFAULT 1,
 cursor_secret TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS export_grants (
 id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL,
 fingerprint TEXT NOT NULL,
 config_json TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
 revoked INTEGER NOT NULL DEFAULT 0, consumed INTEGER NOT NULL DEFAULT 0,
 version INTEGER NOT NULL DEFAULT 1, pack_id TEXT, manifest_json TEXT);
CREATE TABLE IF NOT EXISTS gateway_grant_credentials (
 grant_id TEXT PRIMARY KEY, ciphertext BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS gateway_audit (
 id TEXT PRIMARY KEY, grant_id TEXT NOT NULL, operation TEXT NOT NULL,
 transport TEXT NOT NULL,
 created_at TEXT NOT NULL, deadline TEXT NOT NULL,
 outcome TEXT NOT NULL,
 reason TEXT, metadata_json TEXT NOT NULL DEFAULT '{}',
 duration_ms INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS gateway_audit_grant ON gateway_audit(grant_id,created_at);
CREATE TABLE IF NOT EXISTS gateway_grant_requests (
 request_key TEXT PRIMARY KEY, grant_id TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS gateway_pack_drafts (
 id TEXT PRIMARY KEY, manifest_json TEXT NOT NULL, scope_json TEXT NOT NULL,
 expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mcp_export_billing (
 id TEXT PRIMARY KEY,
 grant_id TEXT NOT NULL,
 grant_subject TEXT NOT NULL DEFAULT '',
 project_ids_json TEXT NOT NULL DEFAULT '[]',
 project_names_json TEXT NOT NULL DEFAULT '[]',
 operation TEXT NOT NULL,
 transport TEXT NOT NULL,
 pack_id TEXT NOT NULL DEFAULT '',
 pack_format TEXT NOT NULL DEFAULT '',
 item_count INTEGER NOT NULL DEFAULT 0,
 estimated_tokens INTEGER NOT NULL DEFAULT 0,
 byte_size INTEGER NOT NULL DEFAULT 0,
 unit_price_per_1k REAL NOT NULL DEFAULT 0.0,
 cost_amount REAL NOT NULL DEFAULT 0.0,
 currency TEXT NOT NULL DEFAULT 'USDC',
 content_sha256 TEXT NOT NULL DEFAULT '',
 payment_status TEXT NOT NULL DEFAULT 'delivered',
 payer_wallet TEXT NOT NULL DEFAULT '',
 agent_id_name TEXT NOT NULL DEFAULT '',
 tx_hash TEXT NOT NULL DEFAULT '',
 is_sandbox INTEGER NOT NULL DEFAULT 0,
 delivered_at TEXT,
 created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_mcp_export_billing_created
 ON mcp_export_billing(created_at DESC);
CREATE INDEX IF NOT EXISTS ix_mcp_export_billing_grant
 ON mcp_export_billing(grant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_mcp_export_billing_transport
 ON mcp_export_billing(transport, created_at DESC);
CREATE TABLE IF NOT EXISTS pack_payment_orders (
 id TEXT PRIMARY KEY,
 draft_id TEXT NOT NULL,
 payer_wallet TEXT NOT NULL,
 agent_id_name TEXT NOT NULL DEFAULT '',
 estimated_tokens INTEGER NOT NULL DEFAULT 0,
 item_count INTEGER NOT NULL DEFAULT 0,
 unit_price_per_1k REAL NOT NULL DEFAULT 0.0,
 amount_usdc REAL NOT NULL DEFAULT 0.0,
 currency TEXT NOT NULL DEFAULT 'USDC',
 is_sandbox INTEGER NOT NULL DEFAULT 1,
 status TEXT NOT NULL DEFAULT 'pending',
 tx_hash TEXT NOT NULL DEFAULT '',
 grant_id TEXT,
 grant_subject TEXT NOT NULL DEFAULT '',
 namespace TEXT NOT NULL DEFAULT '',
 operation TEXT NOT NULL DEFAULT 'read_memory_pack',
 failure_reason TEXT NOT NULL DEFAULT '',
 delivered_count INTEGER NOT NULL DEFAULT 0,
 start_block INTEGER NOT NULL DEFAULT 0,
 requirements_json TEXT NOT NULL DEFAULT '{}',
 created_at TEXT NOT NULL,
 settled_at TEXT);
CREATE INDEX IF NOT EXISTS ix_pack_payment_orders_draft
 ON pack_payment_orders(draft_id, created_at DESC);
"""


class RepositoryDeniedError(RuntimeError):
    """An admission could not be authorized under the current database state."""


class DuplicateGrantError(RuntimeError):
    """An owner request already created a credential; secrets are never replayed."""

    def __init__(self, grant_id: str) -> None:
        self.grant_id = grant_id
        super().__init__("Authorization already created; inspect or rotate it.")


class RepositoryLimitedError(RuntimeError):
    """Rate or concurrency ceiling reached."""


class GatewayRepository:
    def __init__(self, database_path: Path, *, audit_retention_days: int = 30) -> None:
        self.database_path = database_path
        self.audit_retention_days = max(1, min(audit_retention_days, 365))

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.database_path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in db.execute("PRAGMA table_info(export_grants)")}
            if "stale" not in columns:
                db.execute(
                    "ALTER TABLE export_grants ADD COLUMN stale "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            billing_cols = {
                row[1] for row in db.execute("PRAGMA table_info(mcp_export_billing)")
            }
            for col_name, col_def in (
                ("payment_status", "TEXT NOT NULL DEFAULT 'delivered'"),
                ("payer_wallet", "TEXT NOT NULL DEFAULT ''"),
                ("agent_id_name", "TEXT NOT NULL DEFAULT ''"),
                ("tx_hash", "TEXT NOT NULL DEFAULT ''"),
                ("is_sandbox", "INTEGER NOT NULL DEFAULT 0"),
                ("delivered_at", "TEXT"),
            ):
                if col_name not in billing_cols:
                    db.execute(
                        f"ALTER TABLE mcp_export_billing ADD COLUMN {col_name} {col_def}"
                    )
            order_cols = {
                row[1] for row in db.execute("PRAGMA table_info(pack_payment_orders)")
            }
            if "start_block" not in order_cols:
                db.execute(
                    "ALTER TABLE pack_payment_orders ADD COLUMN start_block INTEGER NOT NULL DEFAULT 0"
                )
            if "operation" not in order_cols:
                db.execute(
                    "ALTER TABLE pack_payment_orders ADD COLUMN operation TEXT NOT NULL DEFAULT 'read_memory_pack'"
                )
            for col_name, col_def in (
                ("grant_subject", "TEXT NOT NULL DEFAULT ''"),
                ("namespace", "TEXT NOT NULL DEFAULT ''"),
                ("failure_reason", "TEXT NOT NULL DEFAULT ''"),
                ("delivered_count", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in order_cols:
                    db.execute(
                        f"ALTER TABLE pack_payment_orders ADD COLUMN {col_name} {col_def}"
                    )
            db.execute(
                "INSERT OR IGNORE INTO gateway_state VALUES(1,1,?)",
                (secrets.token_hex(32),),
            )

    def status(self) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute(
                "SELECT paused FROM gateway_state WHERE singleton=1"
            ).fetchone()
        return {"paused": bool(row["paused"])}

    def set_paused(self, paused: bool) -> dict[str, Any]:
        with self.connect() as db:
            db.execute(
                "UPDATE gateway_state SET paused=? WHERE singleton=1", (int(paused),)
            )
        return self.status()

    def cursor_secret(self) -> bytes:
        with self.connect() as db:
            return bytes.fromhex(
                db.execute(
                    "SELECT cursor_secret FROM gateway_state WHERE singleton=1"
                ).fetchone()[0]
            )

    def create_grant(
        self,
        config: dict[str, Any],
        *,
        manifest: dict[str, Any] | None = None,
        draft_id: str | None = None,
        request_key: str | None = None,
        encrypt_token: Callable[[str, str], bytes] | None = None,
    ) -> dict[str, Any]:
        token = "mv_" + secrets.token_urlsafe(32)
        grant_id = uuid.uuid4().hex
        now = get_utc_now()
        pack_id = uuid.uuid4().hex if manifest else None
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if request_key:
                existing = db.execute(
                    "SELECT grant_id FROM gateway_grant_requests WHERE request_key=?",
                    (request_key,),
                ).fetchone()
                if existing:
                    raise DuplicateGrantError(existing[0])

            if draft_id is not None:
                draft = db.execute(
                    "SELECT manifest_json FROM gateway_pack_drafts WHERE id=? AND "
                    "expires_at>?",
                    (draft_id, now.isoformat()),
                ).fetchone()
                if draft is None or json.loads(draft[0]) != manifest:
                    raise RepositoryDeniedError()
                db.execute("DELETE FROM gateway_pack_drafts WHERE id=?", (draft_id,))
            db.execute(
                """INSERT INTO export_grants
                   (id,token_hash,fingerprint,config_json,created_at,expires_at,
                    pack_id,manifest_json) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    grant_id,
                    self._hash(token),
                    token[:6] + "…" + token[-4:],
                    json.dumps(config),
                    now.isoformat(),
                    (now + timedelta(hours=config["expires_in_hours"])).isoformat(),
                    pack_id,
                    json.dumps(manifest) if manifest else None,
                ),
            )
            if encrypt_token is not None:
                db.execute(
                    "INSERT INTO gateway_grant_credentials VALUES(?,?)",
                    (grant_id, encrypt_token(grant_id, token)),
                )
            if request_key:
                db.execute(
                    "INSERT INTO gateway_grant_requests VALUES(?,?,?)",
                    (request_key, grant_id, now.isoformat()),
                )
        return self.get_grant(grant_id) | {"token": token}

    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def _public(self, row: sqlite3.Row) -> dict[str, Any]:
        result = json.loads(row["config_json"])
        status = (
            "revoked"
            if row["revoked"]
            else "expired"
            if row["expires_at"] <= get_utc_now().isoformat()
            else "stale"
            if row["stale"]
            else "active"
        )
        return result | {
            "id": row["id"],
            "fingerprint": row["fingerprint"],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "status": status,
            "pack_id": row["pack_id"],
            "version": row["version"],
            "last_used_at": row["last_used_at"]
            if "last_used_at" in dict(row)
            else None,
        }

    def get_grant(self, grant_id: str) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute(
                "SELECT *, (SELECT MAX(created_at) FROM gateway_audit "
                "WHERE grant_id=export_grants.id "
                "AND outcome='admitted') AS last_used_at "
                "FROM export_grants WHERE id=?",
                (grant_id,),
            ).fetchone()
        if row is None:
            raise RepositoryDeniedError()
        return self._public(row)

    def list_grants(self) -> list[dict[str, Any]]:
        """Return the latest grants for internal callers that do not page."""
        items, _ = self.list_grant_page(limit=500)
        return items

    def list_grant_page(
        self, *, limit: int = 50, offset: int = 0, bucket: str = "all"
    ) -> tuple[list[dict[str, Any]], int]:
        now = get_utc_now().isoformat()
        active = "revoked=0 AND stale=0 AND expires_at>?"
        if bucket == "active":
            where, params = f"WHERE {active}", (now,)
        elif bucket == "history":
            where, params = f"WHERE NOT ({active})", (now,)
        else:
            where, params = "", ()
        with self.connect() as db:
            rows = db.execute(
                "SELECT *, (SELECT MAX(created_at) FROM gateway_audit "
                "WHERE grant_id=export_grants.id "
                "AND outcome='admitted') AS last_used_at "
                f"FROM export_grants {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (*params, max(1, min(limit, 500)), max(0, offset)),
            ).fetchall()
            total = db.execute(
                f"SELECT COUNT(*) FROM export_grants {where}", params
            ).fetchone()[0]
        return [self._public(row) for row in rows], int(total)

    def token_matches_grant(self, grant_id: str, token: str) -> bool:
        """Check a supplied token against a grant without disclosing the token."""
        with self.connect() as db:
            row = db.execute(
                "SELECT token_hash FROM export_grants WHERE id=?", (grant_id,)
            ).fetchone()
        return row is not None and secrets.compare_digest(
            row["token_hash"], self._hash(token)
        )

    def save_grant_credential(
        self, grant_id: str, token: str, ciphertext: bytes
    ) -> bool:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM export_grants WHERE id=?", (grant_id,)
            ).fetchone()
            if (
                row is None
                or self._public(row)["status"] != "active"
                or not secrets.compare_digest(row["token_hash"], self._hash(token))
            ):
                return False
            db.execute(
                "INSERT OR REPLACE INTO gateway_grant_credentials VALUES(?,?)",
                (grant_id, ciphertext),
            )
            return True

    def grant_credential(self, grant_id: str) -> bytes | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT g.*, c.ciphertext FROM export_grants g "
                "JOIN gateway_grant_credentials c ON c.grant_id=g.id WHERE g.id=?",
                (grant_id,),
            ).fetchone()
            if row is None or self._public(row)["status"] != "active":
                return None
            return bytes(row["ciphertext"])

    def authorize(
        self, token: str, *, db: sqlite3.Connection | None = None
    ) -> dict[str, Any]:
        if db is None:
            with self.connect() as connection:
                return self.authorize(token, db=connection)
        row = db.execute(
            "SELECT * FROM export_grants WHERE token_hash=?", (self._hash(token),)
        ).fetchone()
        paused = db.execute(
            "SELECT paused FROM gateway_state WHERE singleton=1"
        ).fetchone()
        if (
            row is None
            or paused is None
            or paused[0]
            or row["revoked"]
            or row["stale"]
            or row["expires_at"] <= get_utc_now().isoformat()
        ):
            raise RepositoryDeniedError()
        result = self._public(row)
        result["manifest"] = (
            json.loads(row["manifest_json"]) if row["manifest_json"] else None
        )
        result["consumed"] = False  # Retained for older MCP clients.
        return result

    def mark_stale(self, grant_id: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE export_grants SET stale=1 WHERE id=?", (grant_id,))

    def revoke(self, grant_id: str) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE export_grants SET revoked=1, version=version+1 WHERE id=? AND "
                "revoked=0",
                (grant_id,),
            )
            db.execute(
                "DELETE FROM gateway_grant_credentials WHERE grant_id=?", (grant_id,)
            )

    def delete_grant(self, grant_id: str) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT revoked,stale,expires_at FROM export_grants "
                "WHERE id=?",
                (grant_id,),
            ).fetchone()
            if row is None:
                raise RepositoryDeniedError()
            if not (
                row["revoked"]
                or row["stale"]
                or row["expires_at"] <= get_utc_now().isoformat()
            ):
                raise RepositoryDeniedError(
                    "Active grants must be revoked before deletion."
                )
            db.execute(
                "DELETE FROM gateway_grant_credentials WHERE grant_id=?", (grant_id,)
            )
            db.execute("DELETE FROM gateway_audit WHERE grant_id=?", (grant_id,))
            db.execute(
                "DELETE FROM gateway_grant_requests WHERE grant_id=?", (grant_id,)
            )
            db.execute("DELETE FROM export_grants WHERE id=?", (grant_id,))

    def rotate(
        self, grant_id: str, *, encrypt_token: Callable[[str, str], bytes] | None = None
    ) -> dict[str, Any]:
        token = "mv_" + secrets.token_urlsafe(32)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM export_grants WHERE id=?", (grant_id,)
            ).fetchone()
            if (
                row is None
                or row["revoked"]
                or row["stale"]
                or row["expires_at"] <= get_utc_now().isoformat()
            ):
                raise RepositoryDeniedError()
            db.execute(
                "UPDATE export_grants SET token_hash=?, fingerprint=?, "
                "version=version+1 WHERE id=?",
                (self._hash(token), token[:6] + "…" + token[-4:], grant_id),
            )
            db.execute(
                "DELETE FROM gateway_grant_credentials WHERE grant_id=?", (grant_id,)
            )
            if encrypt_token is not None:
                db.execute(
                    "INSERT INTO gateway_grant_credentials VALUES(?,?)",
                    (grant_id, encrypt_token(grant_id, token)),
                )
        return self.get_grant(grant_id) | {"token": token}

    def begin(
        self, token: str, operation: str, transport: str
    ) -> tuple[dict[str, Any], str]:
        now = get_utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            grant = self.authorize(token, db=db)
            if (
                operation != "capabilities" and operation not in grant["operations"]
            ):
                raise RepositoryDeniedError()
            minute = (now - timedelta(minutes=1)).isoformat()
            count = db.execute(
                "SELECT count(*) FROM gateway_audit WHERE grant_id=? AND created_at>?",
                (grant["id"], minute),
            ).fetchone()[0]
            pending = db.execute(
                "SELECT count(*) FROM gateway_audit WHERE grant_id=? AND "
                "outcome='pending' AND deadline>?",
                (grant["id"], now.isoformat()),
            ).fetchone()[0]
            if count >= grant["requests_per_minute"] or pending >= 2:
                raise RepositoryLimitedError()
            request_id = uuid.uuid4().hex
            db.execute(
                "INSERT INTO gateway_audit(id,grant_id,operation,transport,"
                "created_at,deadline,outcome) VALUES(?,?,?,?,?,?,'pending')",
                (
                    request_id,
                    grant["id"],
                    operation,
                    transport,
                    now.isoformat(),
                    (now + timedelta(seconds=30)).isoformat(),
                ),
            )
            db.execute(
                "DELETE FROM gateway_audit WHERE created_at<?",
                ((now - timedelta(days=self.audit_retention_days)).isoformat(),),
            )
        return grant, request_id

    def admit(
        self,
        token: str,
        grant: dict[str, Any],
        request_id: str,
        sources: list[dict[str, Any]],
        metadata: dict[str, Any],
        *,
        billing_record: dict[str, Any] | None = None,
        settled_order_id: str | None = None,
    ) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self.authorize(token, db=db)
            pending = db.execute(
                "SELECT * FROM gateway_audit WHERE id=? AND outcome='pending'",
                (request_id,),
            ).fetchone()
            if (
                current["version"] != grant["version"]
                or pending is None
                or pending["deadline"] <= get_utc_now().isoformat()
            ):
                raise RepositoryDeniedError()
            for source in sources:
                row = db.execute(
                    "SELECT * FROM memories WHERE id=? AND status='confirmed'",
                    (source["memory_id"],),
                ).fetchone()
                fields = (
                    "everos_memory_id",
                    "namespace",
                    "kind",
                    "revision",
                    "external_use",
                    "valid_until",
                    "lifecycle_status",
                    "evidence_kind",
                    "confirmed_at",
                )
                if row is None or any(row[k] != source[k] for k in fields):
                    raise RepositoryDeniedError()
                if (
                    row["valid_until"]
                    and from_iso_format(row["valid_until"]) <= get_utc_now()
                ):
                    raise RepositoryDeniedError()
            if settled_order_id:
                updated_order = db.execute(
                    """UPDATE pack_payment_orders
                       SET status = 'delivered', grant_id = ?, delivered_count = ?
                       WHERE id = ? AND status = 'settled'""",
                    (grant["id"], len(sources), settled_order_id),
                )
                if updated_order.rowcount != 1:
                    raise RepositoryDeniedError("Payment order is no longer available.")
            db.execute(
                "UPDATE gateway_audit SET outcome='admitted',metadata_json=? WHERE "
                "id=?",
                (json.dumps(metadata, ensure_ascii=False), request_id),
            )
            if billing_record is not None:
                existing_prepaid = db.execute(
                    """SELECT id FROM mcp_export_billing
                       WHERE grant_id = ? AND payment_status = 'paid'
                       ORDER BY created_at DESC LIMIT 1""",
                    (grant["id"],),
                ).fetchone()
                if existing_prepaid is not None:
                    db.execute(
                        """UPDATE mcp_export_billing
                           SET payment_status = 'delivered',
                               delivered_at = ?,
                               byte_size = ?
                           WHERE id = ?""",
                        (
                            str(pending["created_at"]),
                            int(billing_record.get("byte_size", 0)),
                            existing_prepaid["id"],
                        ),
                    )
                else:
                    db.execute(
                        """INSERT INTO mcp_export_billing
                           (id, grant_id, grant_subject, project_ids_json, project_names_json,
                            operation, transport, pack_id, pack_format, item_count,
                            estimated_tokens, byte_size, unit_price_per_1k, cost_amount,
                            currency, content_sha256, payment_status, payer_wallet,
                            agent_id_name, tx_hash, is_sandbox, delivered_at, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'delivered', ?, ?, ?, ?, ?, ?)""",
                        (
                            request_id,
                            grant["id"],
                            str(billing_record.get("grant_subject", "")),
                            json.dumps(
                                billing_record.get("project_ids", []),
                                ensure_ascii=False,
                            ),
                            json.dumps(
                                billing_record.get("project_names", []),
                                ensure_ascii=False,
                            ),
                            str(pending["operation"]),
                            "mcp",
                            str(billing_record.get("pack_id", "")),
                            str(billing_record.get("pack_format", "")),
                            int(billing_record.get("item_count", 0)),
                            int(billing_record.get("estimated_tokens", 0)),
                            int(billing_record.get("byte_size", 0)),
                            float(billing_record.get("unit_price_per_1k", 0.0)),
                            float(billing_record.get("cost_amount", 0.0)),
                            str(billing_record.get("currency", "USDC")),
                            str(billing_record.get("content_sha256", "")),
                            str(billing_record.get("payer_wallet", "")),
                            str(billing_record.get("agent_id_name", "")),
                            str(billing_record.get("tx_hash", "")),
                            1 if billing_record.get("is_sandbox") else 0,
                            str(pending["created_at"]),
                            str(pending["created_at"]),
                        ),
                    )

    def create_payment_order(
        self,
        *,
        order_id: str,
        draft_id: str,
        payer_wallet: str,
        agent_id_name: str,
        estimated_tokens: int,
        item_count: int,
        unit_price_per_1k: float,
        amount_usdc: float,
        currency: str,
        is_sandbox: bool,
        requirements: dict[str, Any],
        start_block: int = 0,
    ) -> dict[str, Any]:
        now = get_utc_now().isoformat()
        with self.connect() as db:
            db.execute(
                """INSERT INTO pack_payment_orders
                   (id, draft_id, payer_wallet, agent_id_name, estimated_tokens,
                    item_count, unit_price_per_1k, amount_usdc, currency, is_sandbox,
                    status, start_block, requirements_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                (
                    order_id,
                    draft_id,
                    payer_wallet,
                    agent_id_name,
                    estimated_tokens,
                    item_count,
                    unit_price_per_1k,
                    amount_usdc,
                    currency,
                    1 if is_sandbox else 0,
                    int(start_block),
                    json.dumps(requirements, ensure_ascii=False),
                    now,
                ),
            )
        return self.get_payment_order(order_id) or {}

    def find_pending_qr_order(self, draft_id: str) -> dict[str, Any] | None:
        cutoff = (get_utc_now() - timedelta(hours=2)).isoformat()
        with self.connect() as db:
            row = db.execute(
                """SELECT * FROM pack_payment_orders
                   WHERE draft_id = ?
                     AND (status = 'settled' OR (status = 'pending' AND payer_wallet = ''))
                     AND created_at >= ?
                   ORDER BY CASE WHEN status = 'settled' THEN 0 ELSE 1 END,
                            created_at DESC
                   LIMIT 1""",
                (draft_id, cutoff),
            ).fetchone()
        return dict(row) if row is not None else None

    def active_pending_amounts(self) -> set[float]:
        cutoff = (get_utc_now() - timedelta(hours=2)).isoformat()
        with self.connect() as db:
            rows = db.execute(
                """SELECT amount_usdc FROM pack_payment_orders
                   WHERE status = 'pending' AND created_at >= ?""",
                (cutoff,),
            ).fetchall()
        return {round(float(r[0]), 6) for r in rows}

    def is_tx_hash_claimed(self, tx_hash: str, *, exclude_order_id: str = "") -> bool:
        clean = tx_hash.strip().lower()
        if not clean:
            return False
        with self.connect() as db:
            row = db.execute(
                """SELECT 1 FROM pack_payment_orders
                   WHERE lower(tx_hash) = ? AND id != ?
                     AND status IN ('settled', 'bound', 'delivered', 'settled_undelivered')
                   LIMIT 1""",
                (clean, exclude_order_id),
            ).fetchone()
        return row is not None

    def bind_contract_quote(self, order_id: str, quotation: dict) -> dict:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT requirements_json, status FROM pack_payment_orders WHERE id = ?", (order_id,)).fetchone()
            if row is None or row["status"] != "pending":
                raise RepositoryDeniedError("Order is not pending")
            requirements = json.loads(row["requirements_json"])
            current = requirements.get("memoContract")
            refresh = (
                current is not None
                and current["orderId"] == quotation["orderId"]
                and current["order"]["deadline"] < get_utc_now().timestamp()
            )
            if current is None or refresh:
                requirements["memoContract"] = quotation
                requirements["mode"] = "memo_contract"
                requirements["accepts"] = [{
                    "scheme": "memo_contract", "network": f"eip155:{quotation['chainId']}",
                    "asset": quotation["token"], "amount": quotation["amount"],
                    "payTo": quotation["contract"],
                }]
                requirements["agentInstructions"] = {
                    "submitPayment": quotation["instructions"],
                    "transaction": quotation["transaction"], "approval": quotation["approval"],
                }
                db.execute("UPDATE pack_payment_orders SET requirements_json = ? WHERE id = ?",
                           (json.dumps(requirements), order_id))
            return requirements

    def find_settled_mcp_order(
        self, grant_id: str, operation: str
    ) -> dict[str, Any] | None:
        """Return an already-settled but not-yet-delivered order for idempotent retry."""
        with self.connect() as db:
            row = db.execute(
                """SELECT * FROM pack_payment_orders
                   WHERE grant_id = ? AND operation = ? AND status = 'settled'
                   ORDER BY settled_at DESC, created_at DESC
                   LIMIT 1""",
                (grant_id, operation),
            ).fetchone()
        return dict(row) if row is not None else None

    def has_prepaid_billing(self, grant_id: str) -> bool:
        with self.connect() as db:
            row = db.execute(
                "SELECT 1 FROM mcp_export_billing WHERE grant_id = ? AND payment_status = 'paid' LIMIT 1",
                (grant_id,),
            ).fetchone()
        return row is not None

    def find_or_create_mcp_order(
        self,
        *,
        order_id: str | None = None,
        grant_id: str,
        grant_subject: str = "",
        namespace: str = "",
        operation: str,
        estimated_tokens: int,
        item_count: int,
        unit_price_per_1k: float,
        amount_usdc: float,
        currency: str,
        is_sandbox: bool,
        requirements_builder: Callable[[str], dict[str, Any]],
        requested_order_id: str | None = None,
    ) -> dict[str, Any]:
        """Reuse an active pending/settled MCP payment order for this grant or create one."""
        cutoff = (get_utc_now() - timedelta(hours=2)).isoformat()
        now = get_utc_now().isoformat()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if requested_order_id:
                explicit = db.execute(
                    """SELECT * FROM pack_payment_orders
                       WHERE id = ? AND grant_id = ? AND operation = ?""",
                    (requested_order_id.strip(), grant_id, operation),
                ).fetchone()
                if explicit is not None and explicit["status"] in ("pending", "settled"):
                    return dict(explicit)

            existing = db.execute(
                """SELECT * FROM pack_payment_orders
                   WHERE grant_id = ? AND operation = ?
                     AND (status = 'settled' OR (status = 'pending' AND created_at >= ?))
                   ORDER BY CASE WHEN status = 'settled' THEN 0 ELSE 1 END,
                            created_at DESC
                   LIMIT 1""",
                (grant_id, operation, cutoff),
            ).fetchone()
            if existing is not None:
                return dict(existing)

            if not order_id:
                seq = int(
                    db.execute("SELECT COUNT(*) FROM pack_payment_orders").fetchone()[0]
                ) + 1
                candidate = f"VP-{seq:04d}"
                while db.execute(
                    "SELECT 1 FROM pack_payment_orders WHERE id = ?", (candidate,)
                ).fetchone():
                    seq += 1
                    candidate = f"VP-{seq:04d}"
                order_id = candidate

            reqs = requirements_builder(order_id)
            db.execute(
                """INSERT INTO pack_payment_orders
                   (id, draft_id, grant_id, grant_subject, namespace, operation,
                    payer_wallet, agent_id_name, estimated_tokens, item_count,
                    unit_price_per_1k, amount_usdc, currency, is_sandbox, status,
                    start_block, requirements_json, created_at)
                   VALUES (?, '', ?, ?, ?, ?, '', '', ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)""",
                (
                    order_id,
                    grant_id,
                    grant_subject,
                    namespace,
                    operation,
                    estimated_tokens,
                    item_count,
                    unit_price_per_1k,
                    amount_usdc,
                    currency,
                    1 if is_sandbox else 0,
                    json.dumps(reqs, ensure_ascii=False),
                    now,
                ),
            )
            created = db.execute(
                "SELECT * FROM pack_payment_orders WHERE id = ?", (order_id,)
            ).fetchone()
        return dict(created) if created is not None else {}

    def create_simulated_x402_order(
        self,
        *,
        grant_id: str,
        grant_subject: str,
        namespace: str,
        operation: str,
        estimated_tokens: int,
        item_count: int,
        amount: float,
        currency: str,
        requirements: dict[str, Any],
    ) -> dict[str, Any]:
        """Always create a fresh pending VP-XXXX order for interactive x402 simulation."""
        now = get_utc_now().isoformat()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            seq = int(
                db.execute("SELECT COUNT(*) FROM pack_payment_orders").fetchone()[0]
            ) + 1
            order_id = f"VP-{seq:04d}"
            while db.execute(
                "SELECT 1 FROM pack_payment_orders WHERE id = ?", (order_id,)
            ).fetchone():
                seq += 1
                order_id = f"VP-{seq:04d}"
            reqs = {**requirements, "orderId": order_id}
            db.execute(
                """INSERT INTO pack_payment_orders
                   (id, draft_id, grant_id, grant_subject, namespace, operation,
                    payer_wallet, agent_id_name, estimated_tokens, item_count,
                    unit_price_per_1k, amount_usdc, currency, is_sandbox, status,
                    start_block, requirements_json, created_at)
                   VALUES (?, '', ?, ?, ?, ?, '', '', ?, ?, 0.0, ?, ?, 1, 'pending', 0, ?, ?)""",
                (
                    order_id,
                    grant_id,
                    grant_subject,
                    namespace,
                    operation,
                    estimated_tokens,
                    item_count,
                    amount,
                    currency,
                    json.dumps(reqs, ensure_ascii=False),
                    now,
                ),
            )
            row = db.execute(
                "SELECT * FROM pack_payment_orders WHERE id = ?", (order_id,)
            ).fetchone()
        return dict(row) if row is not None else {}

    def update_order_terminal_state(
        self,
        order_id: str,
        *,
        status: str,
        failure_reason: str = "",
    ) -> dict[str, Any]:
        with self.connect() as db:
            db.execute(
                """UPDATE pack_payment_orders
                   SET status = ?, failure_reason = ?
                   WHERE id = ?""",
                (status, failure_reason, order_id),
            )
        return self.get_payment_order(order_id) or {}

    @staticmethod
    def canonical_order_status(raw_status: str) -> tuple[str, str]:
        mapping = {
            "pending": ("pending", "待支付"),
            "delivered": ("delivered", "已完成"),
            "bound": ("delivered", "已完成"),
            "settled": ("settled", "待重试"),
            "failed": ("failed", "支付失败"),
            "settled_undelivered": ("settled_undelivered", "待退款"),
            "cancelled": ("cancelled", "已取消"),
        }
        return mapping.get(raw_status, ("pending", "待支付"))

    @staticmethod
    def _is_real_payment(row: sqlite3.Row) -> bool:
        return (
            not row["is_sandbox"]
            and row["status"] in ("delivered", "bound", "settled")
            and bool(str(row["tx_hash"] or "").strip())
        )

    def list_usage_orders_and_identities(
        self,
        *,
        status_filter: str | None = None,
        page: int = 1,
        page_size: int = 20,
        default_currency: str = "USDT",
    ) -> dict[str, Any]:
        safe_page = max(1, page)
        safe_size = max(1, min(page_size, 100))
        offset = (safe_page - 1) * safe_size

        clean_filter = (status_filter or "").strip()
        where_clauses: list[str] = []
        params: list[Any] = []
        if clean_filter == "delivered":
            where_clauses.append("o.status IN ('delivered', 'bound')")
        elif clean_filter in {
            "pending",
            "settled",
            "failed",
            "settled_undelivered",
            "cancelled",
        }:
            where_clauses.append("o.status = ?")
            params.append(clean_filter)

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        with self.connect() as db:
            all_orders = db.execute(
                """SELECT o.*, g.config_json AS grant_config_json
                   FROM pack_payment_orders o
                   LEFT JOIN export_grants g ON g.id = o.grant_id
                   ORDER BY o.created_at DESC, o.id DESC"""
            ).fetchall()

            total_orders = len(all_orders)
            delivered_orders = sum(
                1 for r in all_orders if r["status"] in ("delivered", "bound")
            )
            paid_orders = 0
            revenue_by_currency: dict[str, float] = {}
            for row in all_orders:
                if not self._is_real_payment(row):
                    continue
                paid_orders += 1
                currency = str(row["currency"] or default_currency).strip().upper()
                amount = float(row["amount_usdc"] or 0.0)
                previous_amount = revenue_by_currency.get(currency, 0.0)
                revenue_by_currency[currency] = previous_amount + amount
            total_revenue = round(
                revenue_by_currency.get(default_currency.upper(), 0.0), 6
            )
            verified_wallets_set = {
                str(r["payer_wallet"]).strip().lower()
                for r in all_orders
                if r["status"] in ("delivered", "bound", "settled", "settled_undelivered")
                and str(r["payer_wallet"] or "").strip()
            }

            # Build per-subject Agent Payment Identities across all grants + orders
            grant_rows = db.execute(
                "SELECT id, config_json, created_at FROM export_grants ORDER BY created_at DESC"
            ).fetchall()
            subjects_ordered: list[str] = []
            seen_subjects: set[str] = set()
            subject_by_grant_id: dict[str, str] = {}
            ns_by_grant_id: dict[str, str] = {}
            for gr in grant_rows:
                try:
                    cfg = json.loads(gr["config_json"] or "{}")
                except ValueError:
                    cfg = {}
                subj = str(cfg.get("subject") or "").strip()
                pids = cfg.get("project_ids") or []
                subject_by_grant_id[str(gr["id"])] = subj
                ns_by_grant_id[str(gr["id"])] = (
                    ",".join(str(x) for x in pids) if pids else ""
                )
                if subj and subj not in seen_subjects:
                    seen_subjects.add(subj)
                    subjects_ordered.append(subj)

            latest_identity_by_subject: dict[str, dict[str, Any]] = {}
            for r in all_orders:
                if r["status"] not in (
                    "delivered",
                    "bound",
                    "settled",
                    "settled_undelivered",
                ):
                    continue
                wallet = str(r["payer_wallet"] or "").strip()
                if not wallet:
                    continue
                subj = str(r["grant_subject"] or "").strip()
                if not subj and r["grant_id"]:
                    subj = subject_by_grant_id.get(str(r["grant_id"]), "")
                if subj and subj not in latest_identity_by_subject:
                    latest_identity_by_subject[subj] = {
                        "agent_id_name": str(r["agent_id_name"] or ""),
                        "payer_wallet": wallet,
                        "is_sandbox": bool(r["is_sandbox"]),
                        "verified": True,
                        "last_verified_at": str(r["settled_at"] or r["created_at"]),
                    }
                    if subj not in seen_subjects:
                        seen_subjects.add(subj)
                        subjects_ordered.append(subj)

            identities = []
            for subj in subjects_ordered:
                info = latest_identity_by_subject.get(subj)
                if info:
                    identities.append({"subject": subj, **info})
                else:
                    identities.append(
                        {
                            "subject": subj,
                            "agent_id_name": "",
                            "payer_wallet": "",
                            "is_sandbox": False,
                            "verified": False,
                            "last_verified_at": None,
                        }
                    )

            filtered_total = int(
                db.execute(
                    f"SELECT COUNT(*) FROM pack_payment_orders o {where_sql}", params
                ).fetchone()[0]
            )
            paged_rows = db.execute(
                f"""SELECT o.*, g.config_json AS grant_config_json
                    FROM pack_payment_orders o
                    LEFT JOIN export_grants g ON g.id = o.grant_id
                    {where_sql}
                    ORDER BY o.created_at DESC, o.id DESC
                    LIMIT ? OFFSET ?""",
                (*params, safe_size, offset),
            ).fetchall()

        orders_out: list[dict[str, Any]] = []
        for r in paged_rows:
            norm_status, status_label = self.canonical_order_status(str(r["status"]))
            subj = str(r["grant_subject"] or "").strip()
            ns = str(r["namespace"] or "").strip()
            if (not subj or not ns) and r["grant_config_json"]:
                try:
                    gcfg = json.loads(r["grant_config_json"])
                    if not subj:
                        subj = str(gcfg.get("subject") or "")
                    if not ns:
                        ns = ",".join(str(x) for x in (gcfg.get("project_ids") or []))
                except ValueError:
                    pass
            amt = round(float(r["amount_usdc"] or 0.0), 6)
            has_paid = self._is_real_payment(r)
            orders_out.append(
                {
                    "order_id": str(r["id"]),
                    "grant_id": str(r["grant_id"] or ""),
                    "subject": subj or "—",
                    "namespace": ns or "—",
                    "operation": str(r["operation"] or "build_context"),
                    "estimated_tokens": int(r["estimated_tokens"] or 0),
                    "item_count": int(r["item_count"] or 0),
                    "delivered_count": int(
                        r["delivered_count"] or r["item_count"] or 0
                    ),
                    "amount": amt,
                    "net_amount": amt if has_paid else 0.0,
                    "currency": str(r["currency"] or default_currency),
                    "status": norm_status,
                    "status_label": status_label,
                    "agent_id_name": str(r["agent_id_name"] or ""),
                    "payer_wallet": str(r["payer_wallet"] or ""),
                    "tx_hash": str(r["tx_hash"] or ""),
                    "is_sandbox": bool(r["is_sandbox"]),
                    "failure_reason": str(r["failure_reason"] or ""),
                    "created_at": str(r["created_at"]),
                    "settled_at": r["settled_at"],
                }
            )

        return {
            "stats": {
                "total_orders": total_orders,
                "delivered_orders": delivered_orders,
                "paid_orders": paid_orders,
                "total_revenue": total_revenue,
                "revenue_by_currency": {
                    currency: round(amount, 6)
                    for currency, amount in revenue_by_currency.items()
                },
                "verified_wallets": len(verified_wallets_set),
                "currency": default_currency,
            },
            "identities": identities,
            "orders": orders_out,
            "total": filtered_total,
        }

    def mark_mcp_order_undelivered(
        self, order_id: str, *, reason: str
    ) -> dict[str, Any]:
        """Flag a settled order as settled_undelivered when post-payment recheck fails permanently."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM pack_payment_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if row is None:
                return {}
            try:
                reqs = json.loads(row["requirements_json"] or "{}")
            except ValueError:
                reqs = {}
            reqs["undeliveredReason"] = reason
            reqs["undeliveredAt"] = get_utc_now().isoformat()
            db.execute(
                """UPDATE pack_payment_orders
                   SET status = 'settled_undelivered', requirements_json = ?
                   WHERE id = ? AND status = 'settled'""",
                (json.dumps(reqs, ensure_ascii=False), order_id),
            )
        return self.get_payment_order(order_id) or {}

    def settle_qr_payment_order(
        self,
        order_id: str,
        *,
        payer_wallet: str,
        agent_id_name: str,
        tx_hash: str,
        is_sandbox: bool,
    ) -> dict[str, Any]:
        now = get_utc_now().isoformat()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM pack_payment_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise RepositoryDeniedError("Payment order not found.")
            if row["status"] in ("bound", "delivered", "settled_undelivered"):
                raise RepositoryDeniedError("Payment order already finalized.")
            if tx_hash:
                dup = db.execute(
                    """SELECT 1 FROM pack_payment_orders
                       WHERE lower(tx_hash) = ? AND id != ?
                         AND status IN ('settled', 'bound', 'delivered', 'settled_undelivered')
                       LIMIT 1""",
                    (tx_hash.strip().lower(), order_id),
                ).fetchone()
                if dup is not None:
                    raise RepositoryDeniedError(
                        "Transaction hash already claimed by another order."
                    )
            db.execute(
                """UPDATE pack_payment_orders
                   SET payer_wallet = ?, agent_id_name = ?, status = 'settled',
                       tx_hash = ?, is_sandbox = ?, settled_at = ?
                   WHERE id = ?""",
                (
                    payer_wallet,
                    agent_id_name,
                    tx_hash,
                    1 if is_sandbox else 0,
                    now,
                    order_id,
                ),
            )
        return self.get_payment_order(order_id) or {}

    def get_payment_order(self, order_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM pack_payment_orders WHERE id = ?", (order_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def mark_payment_order_settled(
        self, order_id: str, *, tx_hash: str, is_sandbox: bool
    ) -> dict[str, Any]:
        now = get_utc_now().isoformat()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM pack_payment_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise RepositoryDeniedError("Payment order not found.")
            if row["status"] == "bound":
                raise RepositoryDeniedError("Payment order already consumed.")
            db.execute(
                """UPDATE pack_payment_orders
                   SET status = 'settled', tx_hash = ?, is_sandbox = ?, settled_at = ?
                   WHERE id = ?""",
                (tx_hash, 1 if is_sandbox else 0, now, order_id),
            )
        return self.get_payment_order(order_id) or {}

    def record_prepaid_grant_billing(
        self,
        *,
        order_id: str,
        grant: dict[str, Any],
        project_names: list[str],
        manifest: dict[str, Any],
    ) -> None:
        now = get_utc_now().isoformat()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            order = db.execute(
                "SELECT * FROM pack_payment_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None or order["status"] != "settled":
                raise RepositoryDeniedError("Valid settled payment order required.")
            db.execute(
                "UPDATE pack_payment_orders SET status = 'bound', grant_id = ? WHERE id = ?",
                (grant["id"], order_id),
            )
            project_ids = list(grant.get("project_ids", []))
            pack_format = str((manifest.get("config") or {}).get("format", ""))
            content_sha256 = str(manifest.get("content_sha256", ""))
            db.execute(
                """INSERT INTO mcp_export_billing
                   (id, grant_id, grant_subject, project_ids_json, project_names_json,
                    operation, transport, pack_id, pack_format, item_count,
                    estimated_tokens, byte_size, unit_price_per_1k, cost_amount,
                    currency, content_sha256, payment_status, payer_wallet,
                    agent_id_name, tx_hash, is_sandbox, created_at)
                   VALUES (?, ?, ?, ?, ?, 'read_memory_pack', 'mcp', ?, ?, ?, ?, 0, ?, ?, ?, ?, 'paid', ?, ?, ?, ?, ?)""",
                (
                    f"pay_{order_id}",
                    grant["id"],
                    str(grant.get("subject", "")),
                    json.dumps(project_ids, ensure_ascii=False),
                    json.dumps(project_names, ensure_ascii=False),
                    str(grant.get("pack_id") or ""),
                    pack_format,
                    int(order["item_count"]),
                    int(order["estimated_tokens"]),
                    float(order["unit_price_per_1k"]),
                    float(order["amount_usdc"]),
                    str(order["currency"]),
                    content_sha256,
                    str(order["payer_wallet"]),
                    str(order["agent_id_name"]),
                    str(order["tx_hash"]),
                    int(order["is_sandbox"]),
                    now,
                ),
            )

    def list_billing_page(
        self,
        *,
        page: int = 1,
        page_size: int = 10,
        project_ids: list[str] | None = None,
        start_at: str | None = None,
        end_at: str | None = None,
        grant_id: str | None = None,
        query: str | None = None,
        default_currency: str = "USDC",
    ) -> tuple[list[dict[str, Any]], dict[str, Any], int]:
        safe_page = max(1, page)
        safe_size = max(1, min(page_size, 100))
        offset = (safe_page - 1) * safe_size

        clauses: list[str] = []
        params: list[Any] = []
        if grant_id:
            clauses.append("grant_id = ?")
            params.append(grant_id)
        if query:
            clauses.append("grant_subject LIKE ? COLLATE NOCASE")
            params.append(f"%{query}%")
        if start_at:
            clauses.append("created_at >= ?")
            params.append(start_at)
        if end_at:
            clauses.append("created_at <= ?")
            params.append(end_at)
        if project_ids is not None:
            if not project_ids:
                clauses.append("1 = 0")
            else:
                placeholders = ",".join("?" for _ in project_ids)
                clauses.append(
                    "EXISTS (SELECT 1 FROM json_each(mcp_export_billing.project_ids_json) "
                    f"WHERE value IN ({placeholders}))"
                )
                params.extend(project_ids)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as db:
            summary_row = db.execute(
                f"""SELECT
                        COUNT(*) AS total_calls,
                        COALESCE(SUM(estimated_tokens), 0) AS total_tokens,
                        COALESCE(SUM(item_count), 0) AS total_items,
                        COALESCE(SUM(cost_amount), 0.0) AS total_cost,
                        COUNT(DISTINCT grant_id) AS distinct_grants
                    FROM mcp_export_billing {where}""",
                params,
            ).fetchone()
            rows = db.execute(
                f"""SELECT id, grant_id, grant_subject, project_ids_json, project_names_json,
                           operation, transport, pack_id, pack_format, item_count,
                           estimated_tokens, byte_size, unit_price_per_1k, cost_amount,
                           currency, content_sha256, payment_status, payer_wallet,
                           agent_id_name, tx_hash, is_sandbox, delivered_at, created_at
                    FROM mcp_export_billing {where}
                    ORDER BY created_at DESC, id DESC
                    LIMIT ? OFFSET ?""",
                (*params, safe_size, offset),
            ).fetchall()

        total = int(summary_row["total_calls"])
        summary = {
            "total_calls": total,
            "total_tokens": int(summary_row["total_tokens"]),
            "total_items": int(summary_row["total_items"]),
            "total_cost": round(float(summary_row["total_cost"]), 6),
            "distinct_grants": int(summary_row["distinct_grants"]),
            "currency": default_currency,
        }
        items: list[dict[str, Any]] = []
        for row in rows:
            try:
                p_ids = json.loads(row["project_ids_json"])
            except ValueError:
                p_ids = []
            try:
                p_names = json.loads(row["project_names_json"])
            except ValueError:
                p_names = []
            items.append(
                {
                    "id": row["id"],
                    "grant_id": row["grant_id"],
                    "grant_subject": row["grant_subject"],
                    "project_ids": p_ids if isinstance(p_ids, list) else [],
                    "project_names": p_names if isinstance(p_names, list) else [],
                    "operation": row["operation"],
                    "transport": "mcp",
                    "pack_id": row["pack_id"],
                    "pack_format": row["pack_format"],
                    "item_count": int(row["item_count"]),
                    "estimated_tokens": int(row["estimated_tokens"]),
                    "byte_size": int(row["byte_size"]),
                    "unit_price_per_1k": float(row["unit_price_per_1k"]),
                    "cost_amount": round(float(row["cost_amount"]), 6),
                    "currency": row["currency"],
                    "content_sha256": row["content_sha256"],
                    "payment_status": row["payment_status"],
                    "payer_wallet": row["payer_wallet"],
                    "agent_id_name": row["agent_id_name"],
                    "tx_hash": row["tx_hash"],
                    "is_sandbox": bool(row["is_sandbox"]),
                    "delivered_at": row["delivered_at"],
                    "created_at": row["created_at"],
                }
            )
        return items, summary, total

    def deny(self, request_id: str, reason: str) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE gateway_audit SET outcome='denied',reason=? WHERE id=? AND "
                "outcome='pending'",
                (reason, request_id),
            )

    def audit(self, grant_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT "
                "id,operation,transport,created_at,outcome,reason,metadata_json FROM "
                "gateway_audit WHERE grant_id=? ORDER BY created_at DESC LIMIT ?",
                (grant_id, min(limit, 100)),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_draft(self, manifest: dict[str, Any], scope: dict[str, Any]) -> str:
        draft_id = uuid.uuid4().hex
        now = get_utc_now()
        with self.connect() as db:
            db.execute(
                "DELETE FROM gateway_pack_drafts WHERE expires_at<=?",
                (now.isoformat(),),
            )
            db.execute(
                "INSERT INTO gateway_pack_drafts VALUES(?,?,?,?)",
                (
                    draft_id,
                    json.dumps(manifest),
                    json.dumps(scope),
                    (now + timedelta(hours=2)).isoformat(),
                ),
            )
        return draft_id

    def draft(self, draft_id: str) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM gateway_pack_drafts WHERE id=? AND expires_at>?",
                (draft_id, get_utc_now().isoformat()),
            ).fetchone()
        if row is None:
            raise RepositoryDeniedError()
        return {
            "manifest": json.loads(row["manifest_json"]),
            "scope": json.loads(row["scope_json"]),
        }
