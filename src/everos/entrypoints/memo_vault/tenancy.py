"""Account-owned runtimes selected within each HTTP request scope."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3

from fastapi import FastAPI

from .config import get_settings
from .gateway_runtime import configure_gateway
from .storage import VaultStore


class TenantManager:
    def __init__(self, root_app: FastAPI, store: VaultStore):
        self.root_app = root_app
        self.store = store
        self.apps: dict[str, FastAPI] = {}

    def for_user(self, user_id: str) -> FastAPI:
        namespace = self.store.user_space(user_id)
        return self.for_space(namespace)

    def for_space(self, namespace: str) -> FastAPI:
        if namespace == "legacy":
            return self.root_app
        if namespace in self.apps:
            return self.apps[namespace]
        if len(namespace) != 32 or any(c not in "0123456789abcdef" for c in namespace):
            raise ValueError("Invalid user space")
        store = VaultStore(self.store.data_dir / "users" / namespace)
        store.initialize()
        app = FastAPI()
        app.state.vault_store = store
        app.state.everos_adapter = self.root_app.state.everos_adapter
        configure_gateway(app, store, app.state.everos_adapter)
        if hasattr(self.root_app.state, "owner_security"):
            self._owner_runtime(app, store)
        self.apps[namespace] = app
        return app

    def _owner_runtime(self, app: FastAPI, store: VaultStore) -> None:
        from .agent_chat_runtime import AgentRuntime
        from .agent_chat_service import AgentChatStore
        from .agentlab_runtime import AgentLabRuntime
        from .import_jobs import ImportJobManager
        from .imports import ImportService
        from .openhands_runtime import OpenHandsRuntime
        from .routes.import_jobs import launch_job
        from .swe_runtime import SWERuntime

        app.state.owner_security = self.root_app.state.owner_security
        app.state.agent_chat_store = AgentChatStore(store)
        app.state.agent_chat_store.initialize()
        app.state.agent_runtime = AgentRuntime()
        app.state.openhands_runtime = OpenHandsRuntime(app.state.agent_runtime)
        app.state.swe_runtime = SWERuntime(app.state.agent_runtime)
        app.state.agentlab_runtime = AgentLabRuntime(app.state.agent_runtime)
        app.state.agent_chat_tasks = set()
        app.state.agent_chat_task_map = {}
        app.state.agent_chat_stop_requests = set()
        app.state.extraction_tasks = set()
        app.state.knowledge_delivery_tasks = set()
        app.state.knowledge_export_tasks = set()
        app.state.knowledge_export_semaphore = asyncio.Semaphore(1)
        app.state.extraction_semaphore = asyncio.Semaphore(1)
        settings = get_settings()
        app.state.import_service = ImportService(
            store,
            max_file_bytes=settings.max_import_bytes,
            max_archive_unpacked_bytes=settings.max_archive_unpacked_bytes,
            max_archive_files=settings.max_archive_files,
            max_archive_compression_ratio=settings.max_archive_compression_ratio,
        )
        app.state.import_jobs = ImportJobManager(store, app.state.import_service)
        app.state.import_job_tasks = {}
        app.state.import_job_semaphore = asyncio.Semaphore(2)
        # Reconcile only this user's interrupted jobs, matching root startup behavior.
        with store.connect() as db:
            db.execute("""UPDATE import_batches SET extraction_status='failed',
                       error_code='EXTRACTION_INTERRUPTED',
                       error_message='Vault restarted; retry extraction.'
                       WHERE extraction_status IN ('queued','running')""")
            db.execute("""UPDATE knowledge_export_jobs SET status='failed',
                       error_message='Export interrupted; start again.'
                       WHERE status IN ('queued','running')""")
            db.execute("""UPDATE umif_record_map SET status='delivery_unknown'
                       WHERE status='submitting' AND EXISTS (
                       SELECT 1 FROM knowledge_delivery_jobs j
                       WHERE j.batch_id=umif_record_map.batch_id
                         AND j.record_id=umif_record_map.source_record_id
                         AND j.status='running')""")
            db.execute("""UPDATE knowledge_delivery_jobs SET status='failed',
                       error_code='DELIVERY_INTERRUPTED'
                       WHERE status='queued'""")
            db.execute("""UPDATE knowledge_delivery_jobs SET status='unknown',
                       error_code='DELIVERY_INTERRUPTED'
                       WHERE status IN ('running','reconciling')
                       """)
        for job_id in app.state.import_jobs.recover():
            launch_job(app, job_id)

    def for_token(self, token: str) -> FastAPI | None:
        """Locate the owning database; the gateway rechecks validity."""
        digest = hashlib.sha256(token.encode()).hexdigest()
        spaces = ["legacy"] + [
            row["namespace"]
            for row in self.store.user_spaces()
            if row["namespace"] != "legacy"
        ]
        for namespace in spaces:
            path = (
                self.store.database_path
                if namespace == "legacy"
                else (self.store.data_dir / "users" / namespace / "vault.sqlite3")
            )
            if not path.is_file():
                continue
            try:
                with sqlite3.connect(
                    f"{path.resolve().as_uri()}?mode=ro", uri=True
                ) as db:
                    exists = db.execute(
                        "SELECT 1 FROM export_grants WHERE token_hash = ?", (digest,)
                    ).fetchone()
            except sqlite3.OperationalError:
                # Some account databases have not initialized the gateway yet.
                continue
            if exists:
                return self.for_space(namespace)
        return None

    async def close(self) -> None:
        for app in self.apps.values():
            if not hasattr(app.state, "import_jobs"):
                continue
            for name in (
                "agent_chat_tasks",
                "knowledge_export_tasks",
                "knowledge_delivery_tasks",
                "extraction_tasks",
            ):
                tasks = list(getattr(app.state, name))
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
            app.state.import_jobs.stopping.set()
            tasks = list(app.state.import_job_tasks.values())
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await app.state.agent_runtime.close()


def manager(app: FastAPI) -> TenantManager:
    if (
        not hasattr(app.state, "tenant_manager")
        or app.state.tenant_manager.store.database_path
        != app.state.vault_store.database_path
    ):
        app.state.tenant_manager = TenantManager(app, app.state.vault_store)
    return app.state.tenant_manager
