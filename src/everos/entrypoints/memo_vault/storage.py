"""Local SQLite metadata store for Vault workflow state."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Self

from everos.component.utils.datetime import get_utc_now


class IdentityConflictError(ValueError):
    """Raised when verified external identities map to multiple Vault spaces."""

    def __init__(
        self,
        message: str,
        *,
        user_ids: list[str],
        matches: list[tuple[str, str]],
    ) -> None:
        super().__init__(message)
        self.user_ids = user_ids
        self.matches = matches

_SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
INSERT OR IGNORE INTO schema_version(version) VALUES (1);

CREATE TABLE IF NOT EXISTS vault_identity (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    app_id TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL UNIQUE,
    agent_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS project_spaces (
    app_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    parent_project_id TEXT,
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(app_id, project_id)
);

CREATE TABLE IF NOT EXISTS import_batches (
    id TEXT PRIMARY KEY,
    source_name TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    namespace TEXT,
    status TEXT NOT NULL,
    extraction_status TEXT NOT NULL DEFAULT 'not_started',
    source_type TEXT NOT NULL DEFAULT 'generic',
    original_filename TEXT NOT NULL DEFAULT '',
    file_size INTEGER NOT NULL DEFAULT 0,
    parser_version TEXT NOT NULL DEFAULT '',
    conversation_count INTEGER NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0,
    duplicate_message_count INTEGER NOT NULL DEFAULT 0,
    raw_relpath TEXT NOT NULL DEFAULT '',
    archived_at TEXT,
    extraction_method TEXT,
    extraction_result_json TEXT,
    app_id TEXT NOT NULL DEFAULT '',
    project_id TEXT NOT NULL DEFAULT 'personal',
    user_id TEXT NOT NULL DEFAULT '',
    agent_id TEXT NOT NULL DEFAULT '',
    error_code TEXT,
    error_message TEXT,
    error_stage TEXT,
    umif_package_relpath TEXT,
    umif_package_id TEXT,
    umif_record_count INTEGER NOT NULL DEFAULT 0,
    umif_validation_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_import_batches_hash
    ON import_batches(file_sha256);

CREATE TABLE IF NOT EXISTS evidence_files (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES import_batches(id),
    relative_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    media_type TEXT NOT NULL,
    original_name TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS umif_record_map (
    batch_id TEXT NOT NULL REFERENCES import_batches(id),
    source_record_id TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT,
    status TEXT NOT NULL DEFAULT 'archived',
    error_stage TEXT,
    error_code TEXT,
    last_error TEXT,
    PRIMARY KEY(batch_id, source_record_id)
);

CREATE TABLE IF NOT EXISTS knowledge_export_jobs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    status TEXT NOT NULL,
    error_message TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS knowledge_delivery_jobs (
    batch_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    record_file TEXT NOT NULL,
    status TEXT NOT NULL,
    target_id TEXT,
    error_code TEXT,
    error_message TEXT,
    PRIMARY KEY(batch_id, record_id, record_file)
);

CREATE TABLE IF NOT EXISTS import_content_reviews (
    batch_id TEXT NOT NULL REFERENCES import_batches(id),
    source_record_id TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('knowledge', 'vault_only', 'exclude')),
    reviewer_id TEXT NOT NULL,
    app_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    decided_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(batch_id, source_record_id)
);

CREATE TABLE IF NOT EXISTS normalized_messages (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES import_batches(id),
    conversation_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    timestamp_ms INTEGER,
    content_sha256 TEXT NOT NULL,
    source_message_id TEXT,
    is_duplicate INTEGER NOT NULL DEFAULT 0,
    memory_input INTEGER NOT NULL DEFAULT 1,
    UNIQUE(batch_id, conversation_id, ordinal)
);

CREATE TABLE IF NOT EXISTS normalized_tool_events (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES import_batches(id),
    conversation_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    source_event_id TEXT NOT NULL,
    source_event_seq INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    timestamp_ms INTEGER NOT NULL,
    turn INTEGER,
    step INTEGER,
    call_id TEXT,
    tool_name TEXT,
    arguments_json TEXT,
    result_content_json TEXT,
    result_text TEXT,
    is_error INTEGER,
    source_event_seqs_json TEXT NOT NULL DEFAULT '[]',
    content_sha256 TEXT NOT NULL,
    is_duplicate INTEGER NOT NULL DEFAULT 0,
    source_content_sha256 TEXT,
    UNIQUE(batch_id, conversation_id, ordinal),
    UNIQUE(batch_id, conversation_id, source_event_id)
);
CREATE INDEX IF NOT EXISTS ix_tool_events_call_id
    ON normalized_tool_events(batch_id, call_id, source_event_seq);
CREATE INDEX IF NOT EXISTS ix_tool_events_source_seq
    ON normalized_tool_events(batch_id, conversation_id, source_event_seq);

CREATE TABLE IF NOT EXISTS import_events (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES import_batches(id),
    event_type TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS candidates (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES import_batches(id),
    everos_scope TEXT NOT NULL,
    everos_memory_id TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    kind TEXT NOT NULL,
    memory_type TEXT NOT NULL DEFAULT 'atomic_fact',
    metadata_json TEXT,
    source_segment_json TEXT,
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    evidence_kind TEXT,
    external_use TEXT NOT NULL DEFAULT 'ask',
    origin TEXT NOT NULL DEFAULT 'import',
    target_project_id TEXT,
    validity_days INTEGER,
    valid_until TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS candidate_evidence (
    candidate_id TEXT NOT NULL REFERENCES candidates(id),
    message_id TEXT NOT NULL REFERENCES normalized_messages(id),
    char_start INTEGER,
    char_end INTEGER,
    quote TEXT NOT NULL,
    quote_sha256 TEXT NOT NULL,
    PRIMARY KEY(candidate_id, message_id, char_start, char_end)
);

CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    everos_memory_id TEXT NOT NULL UNIQUE,
    namespace TEXT NOT NULL,
    kind TEXT NOT NULL,
    memory_type TEXT NOT NULL DEFAULT 'atomic_fact',
    status TEXT NOT NULL DEFAULT 'confirmed',
    revision INTEGER NOT NULL DEFAULT 1,
    evidence_kind TEXT NOT NULL,
    external_use TEXT NOT NULL DEFAULT 'ask',
    origin TEXT NOT NULL DEFAULT 'import',
    valid_until TEXT,
    lifecycle_status TEXT NOT NULL DEFAULT 'active',
    withdrawn_at TEXT,
    deleted_at TEXT,
    confirmed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS memory_lifecycle_events (
    id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL REFERENCES memories(id),
    action TEXT NOT NULL,
    from_revision INTEGER NOT NULL,
    to_revision INTEGER NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_lifecycle_revision
    ON memory_lifecycle_events(memory_id, to_revision);

CREATE TABLE IF NOT EXISTS adp_traces (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES import_batches(id),
    payload_json TEXT NOT NULL,
    redacted_json TEXT,
    consent INTEGER NOT NULL DEFAULT 0,
    validation_status TEXT NOT NULL DEFAULT 'pending'
);

CREATE TABLE IF NOT EXISTS exports (
    id TEXT PRIMARY KEY,
    export_type TEXT NOT NULL,
    format TEXT NOT NULL,
    item_ids_json TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS data_vault_records (
    request_id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL,
    title TEXT NOT NULL,
    source_url TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT '',
    capture_mode TEXT NOT NULL DEFAULT 'page',
    capture_scope TEXT NOT NULL DEFAULT '',
    unit_count INTEGER NOT NULL,
    html_relpath TEXT NOT NULL,
    html_sha256 TEXT NOT NULL,
    html_bytes INTEGER NOT NULL,
    payload_relpath TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_data_vault_records_created
    ON data_vault_records(created_at DESC);

CREATE TABLE IF NOT EXISTS agent_vault_deliveries (
    request_id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL UNIQUE,
    batch_id TEXT NOT NULL UNIQUE REFERENCES import_batches(id),
    project_id TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'chatgpt',
    title TEXT NOT NULL,
    source_url TEXT NOT NULL,
    unit_count INTEGER NOT NULL,
    payload_relpath TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_agent_vault_deliveries_created
    ON agent_vault_deliveries(created_at DESC);

CREATE TABLE IF NOT EXISTS vault_email_users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS vault_agent_id_registrations (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending_payment',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vault_registration_payments (
    registration_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    payer TEXT NOT NULL,
    quotation TEXT NOT NULL,
    tx_hash TEXT UNIQUE,
    user_id TEXT,
    active_name TEXT UNIQUE,
    active_payer TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS vault_user_spaces (
    user_id TEXT PRIMARY KEY REFERENCES vault_email_users(id),
    namespace TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS vault_plugin_tokens (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES vault_email_users(id),
    created_at TEXT NOT NULL,
    auth_env TEXT NOT NULL DEFAULT '',
    external_uid TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS vault_identity_links (
    identity_type TEXT NOT NULL,
    identity_scope TEXT NOT NULL,
    identity_value TEXT NOT NULL,
    user_id TEXT NOT NULL REFERENCES vault_email_users(id),
    created_at TEXT NOT NULL,
    PRIMARY KEY (identity_type, identity_scope, identity_value)
);
CREATE INDEX IF NOT EXISTS ix_vault_identity_links_user
    ON vault_identity_links(user_id);

CREATE TABLE IF NOT EXISTS vault_wallet_challenges (
    nonce TEXT PRIMARY KEY,
    wallet_address TEXT NOT NULL,
    origin TEXT NOT NULL,
    message TEXT NOT NULL,
    expires_at REAL NOT NULL,
    consumed_at REAL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_vault_wallet_challenges_expires
    ON vault_wallet_challenges(expires_at);

CREATE TABLE IF NOT EXISTS vault_auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    email TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_vault_auth_sessions_expires
    ON vault_auth_sessions(expires_at);
"""


class VaultStore:
    """Creates the runtime layout and initializes the first metadata schema."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.database_path = data_dir / "vault.sqlite3"
        self.evidence_dir = data_dir / "evidence"
        self.data_vault_dir = data_dir / "data_vault"

    def initialize(self) -> None:
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        self.data_vault_dir.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.database_path) as connection:
            connection.executescript(_SCHEMA)
            self._migrate_import_schema(connection)
            self._migrate_memory_revision(connection)
            self._migrate_export_metadata(connection)
            self._ensure_identity_and_default_project(connection)

    @staticmethod
    def _migrate_import_schema(connection: sqlite3.Connection) -> None:
        """Add import fields to Vault databases created by the initial skeleton."""
        additions = {
            "import_batches": {
                "source_type": "TEXT NOT NULL DEFAULT 'generic'",
                "original_filename": "TEXT NOT NULL DEFAULT ''",
                "file_size": "INTEGER NOT NULL DEFAULT 0",
                "parser_version": "TEXT NOT NULL DEFAULT ''",
                "conversation_count": "INTEGER NOT NULL DEFAULT 0",
                "message_count": "INTEGER NOT NULL DEFAULT 0",
                "duplicate_message_count": "INTEGER NOT NULL DEFAULT 0",
                "raw_relpath": "TEXT NOT NULL DEFAULT ''",
                "archived_at": "TEXT",
                "extraction_method": "TEXT",
                "extraction_result_json": "TEXT",
                "app_id": "TEXT NOT NULL DEFAULT ''",
                "project_id": "TEXT NOT NULL DEFAULT 'personal'",
                "user_id": "TEXT NOT NULL DEFAULT ''",
                "agent_id": "TEXT NOT NULL DEFAULT ''",
                "error_code": "TEXT",
                "error_message": "TEXT",
                "error_stage": "TEXT",
                "umif_package_relpath": "TEXT",
                "umif_package_id": "TEXT",
                "umif_record_count": "INTEGER NOT NULL DEFAULT 0",
                "umif_validation_json": "TEXT",
            },
            "normalized_messages": {
                "source_message_id": "TEXT",
                "is_duplicate": "INTEGER NOT NULL DEFAULT 0",
                "memory_input": "INTEGER NOT NULL DEFAULT 1",
            },
            "normalized_tool_events": {
                "source_content_sha256": "TEXT",
            },
            "candidates": {
                "memory_type": "TEXT NOT NULL DEFAULT 'atomic_fact'",
                "metadata_json": "TEXT",
                "source_segment_json": "TEXT",
                "origin": "TEXT NOT NULL DEFAULT 'import'",
                "target_project_id": "TEXT",
                "validity_days": "INTEGER",
                "valid_until": "TEXT",
            },
            "memories": {
                "memory_type": "TEXT NOT NULL DEFAULT 'atomic_fact'",
                "origin": "TEXT NOT NULL DEFAULT 'import'",
                "valid_until": "TEXT",
                "lifecycle_status": "TEXT NOT NULL DEFAULT 'active'",
                "withdrawn_at": "TEXT",
                "deleted_at": "TEXT",
            },
            "project_spaces": {
                "parent_project_id": "TEXT",
                "description": "TEXT NOT NULL DEFAULT ''",
            },
            "vault_plugin_tokens": {
                "auth_env": "TEXT NOT NULL DEFAULT ''",
                "external_uid": "TEXT NOT NULL DEFAULT ''",
            },
        }
        for table, columns in additions.items():
            present = {
                row[1] for row in connection.execute(f"PRAGMA table_info({table})")
            }
            for name, declaration in columns.items():
                if name not in present:
                    connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {declaration}"
                    )

    @staticmethod
    def _migrate_memory_revision(connection: sqlite3.Connection) -> None:
        """Separate lifecycle revisions from candidate-review revisions."""
        version = connection.execute(
            "SELECT MAX(version) FROM schema_version"
        ).fetchone()[0]
        if version is None or version < 2:
            connection.execute(
                "UPDATE memories SET revision = 1 WHERE lifecycle_status = 'active'"
            )
            connection.execute(
                "INSERT OR IGNORE INTO schema_version(version) VALUES (2)"
            )

    @staticmethod
    def _migrate_export_metadata(connection: sqlite3.Connection) -> None:
        """Add metadata-only Pack audit fields to existing Vault databases."""
        present = {row[1] for row in connection.execute("PRAGMA table_info(exports)")}
        if "metadata_json" not in present:
            connection.execute(
                "ALTER TABLE exports ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'"
            )

    def record_export(
        self,
        *,
        export_type: str,
        format: str,
        item_revisions: dict[str, int],
        content_sha256: str,
        created_at: str,
        namespace_scope: list[str],
        delivery_action: str,
        confirmed_ask_ids: list[str],
        preview_sha256: str,
    ) -> None:
        """Record Pack audit metadata only; this API accepts no content body."""
        metadata = {
            "item_revisions": item_revisions,
            "namespace_scope": sorted(set(namespace_scope)),
            "delivery_action": delivery_action,
            "confirmed_ask_ids": sorted(set(confirmed_ask_ids)),
            "preview_sha256": preview_sha256,
        }
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO exports
                   (id, export_type, format, item_ids_json, content_sha256, metadata_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    uuid.uuid4().hex,
                    export_type,
                    format,
                    json.dumps(sorted(item_revisions), separators=(",", ":")),
                    content_sha256,
                    json.dumps(
                        metadata,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    created_at,
                ),
            )

    @staticmethod
    def _ensure_identity_and_default_project(connection: sqlite3.Connection) -> None:
        row = connection.execute(
            """SELECT app_id, user_id, agent_id FROM vault_identity
               WHERE singleton_id = 1"""
        ).fetchone()
        if row is None:
            identity_suffix = uuid.uuid4().hex[:20]
            app_id = f"memo_vault_{identity_suffix}"
            user_id = f"user_{identity_suffix}"
            agent_id = f"agent_{identity_suffix}"
            connection.execute(
                """INSERT INTO vault_identity
                   (singleton_id, app_id, user_id, agent_id)
                   VALUES (1, ?, ?, ?)""",
                (app_id, user_id, agent_id),
            )
        else:
            app_id, user_id, agent_id = row

        connection.execute(
            """INSERT OR IGNORE INTO project_spaces (app_id, project_id, name)
               VALUES (?, 'personal', 'Personal Space')""",
            (app_id,),
        )
        connection.execute(
            """UPDATE project_spaces SET name = 'Personal Space'
               WHERE app_id = ? AND project_id = 'personal' AND name = '个人空间'""",
            (app_id,),
        )
        legacy_batches = connection.execute(
            """SELECT id, namespace FROM import_batches WHERE app_id = ''
               AND namespace IS NOT NULL AND namespace != ''"""
        ).fetchall()
        for batch_id, old_namespace in legacy_batches:
            project_id = re.sub(r"[^a-z0-9_-]+", "-", old_namespace.lower()).strip("-_")
            project_id = project_id[:64].strip("-_") or "personal"
            if not project_id[0].isalnum():
                project_id = f"project-{project_id}"[:64]
            connection.execute(
                """INSERT OR IGNORE INTO project_spaces (app_id, project_id, name)
                   VALUES (?, ?, ?)""",
                (app_id, project_id, old_namespace),
            )
            connection.execute(
                "UPDATE import_batches SET project_id = ? WHERE id = ?",
                (project_id, batch_id),
            )
        connection.execute(
            """UPDATE import_batches
               SET app_id = ?, user_id = ?, agent_id = ?,
                   project_id = CASE
                       WHEN project_id IS NULL OR project_id = '' THEN 'personal'
                       ELSE project_id
                   END
               WHERE app_id = '' OR user_id = '' OR agent_id = ''""",
            (app_id, user_id, agent_id),
        )

    def get_identity(self) -> dict[str, str]:
        with self.connect() as connection:
            row = connection.execute(
                """SELECT app_id, user_id, agent_id FROM vault_identity
                   WHERE singleton_id = 1"""
            ).fetchone()
            if row is None:
                raise RuntimeError("Vault identity has not been initialized.")
            return dict(row)

    def list_projects(self) -> list[dict[str, object]]:
        identity = self.get_identity()
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT project_id, name, parent_project_id, description FROM project_spaces
                   WHERE app_id = ? ORDER BY created_at, project_id""",
                (identity["app_id"],),
            ).fetchall()
        by_id = {str(row["project_id"]): dict(row) for row in rows}
        result: list[dict[str, object]] = []
        for row in rows:
            project = by_id[str(row["project_id"])]
            parts = [str(project["name"])]
            parent_id = project["parent_project_id"]
            seen = {str(project["project_id"])}
            depth = 0
            while parent_id and str(parent_id) in by_id:
                parent_key = str(parent_id)
                if parent_key in seen:
                    break
                seen.add(parent_key)
                parent = by_id[parent_key]
                parts.insert(0, str(parent["name"]))
                parent_id = parent["parent_project_id"]
                depth += 1
            project["full_path"] = "/" + "/".join(parts)
            project["depth"] = depth
            result.append(project)
        result.sort(
            key=lambda project: (
                str(project["full_path"]).casefold(),
                str(project["project_id"]),
            )
        )
        return result

    def expand_project_scope(
        self, selected: list[str], allowed: list[str] | None = None
    ) -> list[str]:
        projects = self.list_projects()
        parents = {
            str(project["project_id"]): project["parent_project_id"]
            for project in projects
        }
        roots = set(selected)
        candidates = allowed if allowed is not None else list(parents)
        result: list[str] = []
        for project_id in dict.fromkeys(candidates):
            current: str | None = project_id
            seen: set[str] = set()
            while current and current not in seen:
                if current in roots:
                    result.append(project_id)
                    break
                seen.add(current)
                parent = parents.get(current)
                current = str(parent) if parent else None
        return result

    def create_project(
        self,
        *,
        name: str,
        parent_project_id: str | None,
        description: str = "",
    ) -> dict[str, object]:
        identity = self.get_identity()
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30].strip("-")
        project_id = f"space_{slug or 'project'}_{uuid.uuid4().hex[:10]}"
        with self.connect() as connection:
            if parent_project_id is not None:
                parent = connection.execute(
                    "SELECT 1 FROM project_spaces WHERE app_id = ? AND project_id = ?",
                    (identity["app_id"], parent_project_id),
                ).fetchone()
                if parent is None:
                    raise KeyError(parent_project_id)
            duplicate = connection.execute(
                """SELECT 1 FROM project_spaces
                   WHERE app_id = ? AND ifnull(parent_project_id, '') = ifnull(?, '')
                     AND name = ? COLLATE NOCASE""",
                (identity["app_id"], parent_project_id, name),
            ).fetchone()
            if duplicate is not None:
                raise ValueError(
                    "A project with this name already exists under the selected parent."
                )
            connection.execute(
                """INSERT INTO project_spaces
                   (app_id, project_id, name, parent_project_id, description)
                   VALUES (?, ?, ?, ?, ?)""",
                (identity["app_id"], project_id, name, parent_project_id, description),
            )
        return next(
            project
            for project in self.list_projects()
            if project["project_id"] == project_id
        )

    def has_project(self, project_id: str) -> bool:
        identity = self.get_identity()
        with self.connect() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM project_spaces WHERE app_id = ? AND project_id = ?",
                    (identity["app_id"], project_id),
                ).fetchone()
                is not None
            )

    @staticmethod
    def _ensure_user_space_in_tx(db: sqlite3.Connection, user_id: str) -> str:
        if not db.execute(
            "SELECT 1 FROM vault_user_spaces WHERE namespace = 'legacy'"
        ).fetchone():
            first = db.execute(
                "SELECT id FROM vault_email_users ORDER BY created_at, id LIMIT 1"
            ).fetchone()
            if first:
                db.execute(
                    "INSERT OR IGNORE INTO vault_user_spaces VALUES (?, 'legacy')",
                    (first["id"],),
                )
        row = db.execute(
            "SELECT namespace FROM vault_user_spaces WHERE user_id = ?", (user_id,)
        ).fetchone()
        if row is None:
            if not db.execute(
                "SELECT 1 FROM vault_email_users WHERE id = ?", (user_id,)
            ).fetchone():
                raise ValueError("Unknown account")
            namespace = uuid.uuid4().hex
            db.execute(
                "INSERT INTO vault_user_spaces VALUES (?, ?)", (user_id, namespace)
            )
            return namespace
        return str(row["namespace"])

    def user_space(self, user_id: str) -> str:
        """Bind legacy data once, then allocate a separate durable space per account."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._ensure_user_space_in_tx(db, user_id)

    def user_spaces(self) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM vault_user_spaces")]

    def issue_plugin_token(
        self,
        user_id: str,
        token_hash: str,
        *,
        auth_env: str = "",
        external_uid: str = "",
    ) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM vault_plugin_tokens WHERE user_id = ?", (user_id,))
            db.execute(
                """INSERT INTO vault_plugin_tokens
                   (token_hash, user_id, created_at, auth_env, external_uid)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    token_hash,
                    user_id,
                    get_utc_now().isoformat(),
                    auth_env.strip().lower(),
                    external_uid.strip(),
                ),
            )

    def plugin_token_user(self, token_hash: str) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT u.id, u.email, u.display_name, t.auth_env, t.external_uid
                             FROM vault_plugin_tokens t JOIN vault_email_users u ON u.id = t.user_id
                             WHERE t.token_hash = ?""",
                (token_hash,),
            ).fetchone()
        return dict(row) if row else None

    def revoke_plugin_token(self, user_id: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM vault_plugin_tokens WHERE user_id = ?", (user_id,))

    def resolve_or_create_external_user(
        self,
        *,
        auth_env: str = "",
        external_uid: str = "",
        verified_wallet: str = "",
        verified_email: str = "",
        display_name: str = "",
    ) -> dict[str, str]:
        """Atomically map verified external identities to one Vault user/space.

        If verified identities point to different existing Vault spaces, raises
        ``IdentityConflictError`` without mutating either space.
        """
        norm_uid = external_uid.strip()
        norm_env = (auth_env.strip().lower() or "default") if norm_uid else ""
        norm_wallet = verified_wallet.strip().lower()
        norm_email = verified_email.strip().lower()
        if not (norm_uid or norm_wallet or norm_email):
            raise ValueError("At least one verified identity is required")

        links_to_bind: list[tuple[str, str, str]] = []
        if norm_uid:
            links_to_bind.append(("datadid_uid", norm_env, norm_uid))
        if norm_wallet:
            links_to_bind.append(("wallet", "global", norm_wallet))
        if norm_email:
            links_to_bind.append(("verified_email", "global", norm_email))

        now_iso = get_utc_now().isoformat()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            matches: list[tuple[str, str]] = []

            for id_type, id_scope, id_val in links_to_bind:
                row = db.execute(
                    """SELECT user_id FROM vault_identity_links
                       WHERE identity_type = ? AND identity_scope = ? AND identity_value = ?""",
                    (id_type, id_scope, id_val),
                ).fetchone()
                if row is not None:
                    matches.append((f"{id_type}:{id_scope}:{id_val}", str(row["user_id"])))

            if norm_wallet:
                row = db.execute(
                    """SELECT user_id FROM vault_registration_payments
                       WHERE active_payer = ? AND user_id IS NOT NULL""",
                    (norm_wallet,),
                ).fetchone()
                if row is not None:
                    matches.append((f"registration_wallet:{norm_wallet}", str(row["user_id"])))

            if norm_email:
                row = db.execute(
                    "SELECT id FROM vault_email_users WHERE email = ?",
                    (norm_email,),
                ).fetchone()
                if row is not None:
                    matches.append((f"email_user:{norm_email}", str(row["id"])))

            matched_user_ids = sorted({uid for _, uid in matches if uid})
            if len(matched_user_ids) > 1:
                raise IdentityConflictError(
                    "Verified identities point to multiple existing Vault spaces.",
                    user_ids=matched_user_ids,
                    matches=matches,
                )

            if len(matched_user_ids) == 1:
                user_id = matched_user_ids[0]
                for id_type, id_scope, id_val in links_to_bind:
                    existing_link = db.execute(
                        """SELECT user_id FROM vault_identity_links
                           WHERE identity_type = ? AND identity_scope = ? AND identity_value = ?""",
                        (id_type, id_scope, id_val),
                    ).fetchone()
                    if existing_link is not None and str(existing_link["user_id"]) != user_id:
                        raise IdentityConflictError(
                            "Identity link conflicts with another Vault space.",
                            user_ids=sorted({user_id, str(existing_link["user_id"])}),
                            matches=matches,
                        )
                    db.execute(
                        """INSERT OR IGNORE INTO vault_identity_links
                           (identity_type, identity_scope, identity_value, user_id, created_at)
                           VALUES (?, ?, ?, ?, ?)""",
                        (id_type, id_scope, id_val, user_id, now_iso),
                    )
                db.execute(
                    "UPDATE vault_email_users SET last_login_at = ? WHERE id = ?",
                    (now_iso, user_id),
                )
            else:
                user_id = f"usr_{uuid.uuid4().hex[:16]}"
                if norm_email:
                    account_email = norm_email
                elif norm_wallet:
                    account_email = f"wallet:{norm_wallet}"
                else:
                    account_email = f"datadid:{norm_env}:{norm_uid}"
                resolved_display = (
                    display_name.strip()[:64]
                    or norm_email
                    or (f"{norm_wallet[:6]}...{norm_wallet[-4:]}" if norm_wallet else f"uid:{norm_uid[:8]}")
                )
                db.execute(
                    """INSERT INTO vault_email_users
                       (id, email, password_hash, display_name, created_at, last_login_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (user_id, account_email, "!external", resolved_display, now_iso, now_iso),
                )
                for id_type, id_scope, id_val in links_to_bind:
                    db.execute(
                        """INSERT INTO vault_identity_links
                           (identity_type, identity_scope, identity_value, user_id, created_at)
                           VALUES (?, ?, ?, ?, ?)""",
                        (id_type, id_scope, id_val, user_id, now_iso),
                    )
            self._ensure_user_space_in_tx(db, user_id)
            user_row = db.execute(
                "SELECT id, email, display_name FROM vault_email_users WHERE id = ?",
                (user_id,),
            ).fetchone()
        return {
            "id": str(user_row["id"]),
            "email": str(user_row["email"]),
            "display_name": str(user_row["display_name"]),
        }

    def get_user_identities(self, user_id: str) -> dict[str, object]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT identity_type, identity_scope, identity_value
                   FROM vault_identity_links
                   WHERE user_id = ?
                   ORDER BY created_at, identity_type, identity_scope, identity_value""",
                (user_id,),
            ).fetchall()
            reg_rows = db.execute(
                """SELECT active_payer FROM vault_registration_payments
                   WHERE user_id = ? AND active_payer IS NOT NULL""",
                (user_id,),
            ).fetchall()
        datadid_links: list[dict[str, str]] = []
        wallet_addresses: list[str] = []
        verified_emails: list[str] = []
        for row in rows:
            t = str(row["identity_type"])
            s = str(row["identity_scope"])
            v = str(row["identity_value"])
            if t == "datadid_uid":
                datadid_links.append({"auth_env": s, "uid": v})
            elif t == "wallet" and v not in wallet_addresses:
                wallet_addresses.append(v)
            elif t == "verified_email" and v not in verified_emails:
                verified_emails.append(v)
        for row in reg_rows:
            w = str(row["active_payer"]).strip().lower()
            if w and w not in wallet_addresses:
                wallet_addresses.append(w)
        return {
            "datadid_links": datadid_links,
            "wallet_addresses": wallet_addresses,
            "verified_emails": verified_emails,
        }

    def create_wallet_challenge(
        self,
        *,
        nonce: str,
        wallet_address: str,
        origin: str,
        message: str,
        expires_at: float,
        created_at: str,
        now_ts: float,
    ) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM vault_wallet_challenges WHERE expires_at <= ?",
                (now_ts,),
            )
            db.execute(
                """INSERT INTO vault_wallet_challenges
                   (nonce, wallet_address, origin, message, expires_at, consumed_at, created_at)
                   VALUES (?, ?, ?, ?, ?, NULL, ?)""",
                (nonce, wallet_address.lower(), origin, message, expires_at, created_at),
            )

    def get_wallet_challenge(self, nonce: str) -> dict[str, object] | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT nonce, wallet_address, origin, message, expires_at, consumed_at, created_at
                   FROM vault_wallet_challenges WHERE nonce = ?""",
                (nonce,),
            ).fetchone()
        return dict(row) if row is not None else None

    def consume_wallet_challenge(
        self,
        *,
        nonce: str,
        wallet_address: str,
        origin: str,
        now_ts: float,
    ) -> bool:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                """UPDATE vault_wallet_challenges
                   SET consumed_at = ?
                   WHERE nonce = ?
                     AND wallet_address = ?
                     AND origin = ?
                     AND consumed_at IS NULL
                     AND expires_at > ?""",
                (now_ts, nonce, wallet_address.lower(), origin, now_ts),
            )
            return cursor.rowcount == 1

    def create_agent_id_registration(
        self, *, agent_id: str, password_hash: str, created_at: str
    ) -> str:
        registration_id = f"areg_{uuid.uuid4().hex}"
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO vault_agent_id_registrations
                   (id, agent_id, password_hash, created_at) VALUES (?, ?, ?, ?)""",
                (registration_id, agent_id, password_hash, created_at),
            )
        return registration_id

    def get_agent_registration(self, registration_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM vault_agent_id_registrations WHERE id = ?",
                (registration_id,),
            ).fetchone()
        return dict(row) if row else None

    def agent_registration_conflicts(
        self, registration_id: str, name: str, payer: str
    ) -> bool:
        with self.connect() as db:
            return (
                db.execute(
                    """SELECT 1 FROM vault_registration_payments
                   WHERE registration_id != ?
                     AND (active_name = ? OR active_payer = ?)""",
                    (registration_id, name, payer.lower()),
                ).fetchone()
                is not None
            )

    def bind_registration_payment(self, registration: dict, quotation: dict) -> dict:
        import json

        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT OR IGNORE INTO vault_registration_payments
                       (registration_id, agent_id, payer, quotation) VALUES (?, ?, ?, ?)""",
                (
                    registration["id"],
                    registration["agent_id"],
                    quotation["payer"].lower(),
                    json.dumps(quotation),
                ),
            )
            row = db.execute(
                "SELECT * FROM vault_registration_payments WHERE registration_id = ?",
                (registration["id"],),
            ).fetchone()
            current = json.loads(row["quotation"])
            if (
                current["orderId"] == quotation["orderId"]
                and current["order"]["deadline"] < get_utc_now().timestamp()
                and not row["user_id"]
            ):
                db.execute(
                    "UPDATE vault_registration_payments SET quotation = ? WHERE registration_id = ?",
                    (json.dumps(quotation), registration["id"]),
                )
                row = db.execute(
                    "SELECT * FROM vault_registration_payments WHERE registration_id = ?",
                    (registration["id"],),
                ).fetchone()
        return dict(row)

    def get_registration_payment(self, registration_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM vault_registration_payments WHERE registration_id = ?",
                (registration_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_memo_agent_claim(self, user_id: str) -> dict | None:
        """The paid Vault account ID also identifies its private space."""
        with self.connect() as db:
            row = db.execute(
                """SELECT active_payer AS wallet_address, user_id AS memo_agent_id, tx_hash
                   FROM vault_registration_payments
                   WHERE user_id = ? AND active_payer IS NOT NULL AND tx_hash IS NOT NULL""",
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    def activate_agent_registration(self, registration: dict, tx_hash: str) -> dict:
        now = get_utc_now().isoformat()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            payment = db.execute(
                "SELECT * FROM vault_registration_payments WHERE registration_id = ?",
                (registration["id"],),
            ).fetchone()
            if payment is None:
                raise ValueError("Registration invoice unavailable")
            if payment["user_id"]:
                if payment["tx_hash"] != tx_hash.lower():
                    raise ValueError("Registration already paid using another receipt")
                user_id = payment["user_id"]
            else:
                user_id = f"usr_{uuid.uuid4().hex[:16]}"
                db.execute(
                    """INSERT INTO vault_email_users
                    (id, email, password_hash, display_name, created_at) VALUES (?, ?, ?, ?, ?)""",
                    (
                        user_id,
                        registration["agent_id"],
                        registration["password_hash"],
                        registration["agent_id"],
                        now,
                    ),
                )
                db.execute(
                    """UPDATE vault_registration_payments SET tx_hash = ?, user_id = ?,
                    active_name = agent_id, active_payer = payer WHERE registration_id = ?""",
                    (tx_hash.lower(), user_id, registration["id"]),
                )
                db.execute(
                    "UPDATE vault_agent_id_registrations SET status = 'active' WHERE id = ?",
                    (registration["id"],),
                )
            user = db.execute(
                "SELECT id, email, display_name FROM vault_email_users WHERE id = ?",
                (user_id,),
            ).fetchone()
        return dict(user)

    def create_email_user(
        self,
        *,
        email: str,
        password_hash: str,
        display_name: str,
        created_at: str,
    ) -> dict[str, str]:
        user_id = f"usr_{uuid.uuid4().hex[:16]}"
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO vault_email_users
                   (id, email, password_hash, display_name, created_at, last_login_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (user_id, email, password_hash, display_name, created_at, created_at),
            )
        return {
            "id": user_id,
            "email": email,
            "display_name": display_name,
        }

    def get_email_user_by_email(self, email: str) -> dict[str, str] | None:
        with self.connect() as connection:
            row = connection.execute(
                """SELECT id, email, password_hash, display_name, created_at, last_login_at
                   FROM vault_email_users WHERE email = ?""",
                (email,),
            ).fetchone()
        return dict(row) if row is not None else None

    def touch_email_user_login(self, user_id: str, logged_in_at: str) -> None:
        with self.connect() as connection:
            connection.execute(
                "UPDATE vault_email_users SET last_login_at = ? WHERE id = ?",
                (logged_in_at, user_id),
            )

    def create_auth_session(
        self,
        *,
        token_hash: str,
        user_id: str,
        email: str,
        display_name: str,
        created_at: str,
        expires_at: float,
        now_ts: float,
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                "DELETE FROM vault_auth_sessions WHERE expires_at <= ?",
                (now_ts,),
            )
            connection.execute(
                """INSERT OR REPLACE INTO vault_auth_sessions
                   (token_hash, user_id, email, display_name, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (token_hash, user_id, email, display_name, created_at, expires_at),
            )

    def get_auth_session(
        self, token_hash: str, *, now_ts: float
    ) -> dict[str, str] | None:
        with self.connect() as connection:
            row = connection.execute(
                """SELECT user_id, email, display_name, expires_at
                   FROM vault_auth_sessions
                   WHERE token_hash = ? AND expires_at > ?""",
                (token_hash, now_ts),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": str(row["user_id"]),
            "email": str(row["email"]),
            "display_name": str(row["display_name"]),
        }

    def delete_auth_session(self, token_hash: str) -> None:
        with self.connect() as connection:
            connection.execute(
                "DELETE FROM vault_auth_sessions WHERE token_hash = ?",
                (token_hash,),
            )

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def __enter__(self) -> Self:
        self.initialize()
        return self

    def __exit__(self, *_: object) -> None:
        return None
