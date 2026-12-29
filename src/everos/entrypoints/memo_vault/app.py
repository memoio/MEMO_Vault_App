"""Standalone FastAPI app for the local MEMO Vault console."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from .adapter import EverOSHttpAdapter
from .agent_chat_runtime import AgentRuntime
from .agent_chat_service import AgentChatStore
from .agentlab_runtime import AgentLabRuntime
from .auth import OwnerSecurity, install_owner_security
from .config import get_settings
from .gateway_integration import (
    install_gateway_integration,
    start_gateway_outbox_worker,
    stop_gateway_outbox_worker,
)
from .gateway_integration import router as gateway_integration_router
from .gateway_integration.ops_spaces_extra import (
    DIRECT_ACCESS_DISABLED_CODE,
    DirectAccessGuard,
)
from .gateway_runtime import configure_gateway
from .import_jobs import ImportJobManager
from .imports import ImportService
from .openhands_runtime import OpenHandsRuntime
from .request_limits import ClaudeLocalUploadLimitMiddleware
from .routes import (
    agent_chat,
    billing,
    candidates,
    claude_content,
    data_vault_export,
    exports,
    grants,
    import_jobs,
    imports,
    knowledge_exports,
    memories,
    plugin_ingest,
    projects,
    system,
)
from .storage import VaultStore
from .swe_runtime import SWERuntime

DIRECT_ACCESS_DISABLED_MESSAGE = (
    "Direct Vault business API access is disabled; route via MEMO Agent Gateway."
)


class GatewayOnlyDirectAccessMiddleware:
    """T04：按 MEMO_VAULT_ENFORCE_GATEWAY_ONLY 开关拦截直连私有业务路径。"""

    def __init__(self, app: ASGIApp, guard: DirectAccessGuard | None = None) -> None:
        self.app = app
        self.guard = guard if guard is not None else DirectAccessGuard()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http":
            raw_path = scope.get("raw_path")
            path = (
                raw_path.decode("latin-1")
                if isinstance(raw_path, (bytes, bytearray)) and raw_path
                else str(scope.get("path", ""))
            )
            blocked, code = self.guard.should_block_direct_request(path)
            if blocked:
                response = JSONResponse(
                    {
                        "detail": {
                            "code": code or DIRECT_ACCESS_DISABLED_CODE,
                            "message": DIRECT_ACCESS_DISABLED_MESSAGE,
                        }
                    },
                    status_code=403,
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize Vault-local runtime data when the service starts."""

    settings = get_settings()
    store = VaultStore(settings.data_dir)
    store.initialize()
    app.state.vault_store = store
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
    # This deployment uses a single Vault worker; interrupted work must be retried.
    with store.connect() as connection:
        connection.execute(
            """UPDATE import_batches SET extraction_status = 'failed',
               error_code = 'EXTRACTION_INTERRUPTED',
               error_message = 'Vault restarted during extraction; retry when ready.'
               WHERE extraction_status IN ('queued', 'running')"""
        )
    with store.connect() as connection:
        connection.execute("UPDATE knowledge_export_jobs SET status='failed',error_message='Export interrupted; start again.' WHERE status IN ('queued','running')")
        connection.execute("UPDATE umif_record_map SET status='delivery_unknown' WHERE status='submitting' AND EXISTS (SELECT 1 FROM knowledge_delivery_jobs j WHERE j.batch_id=umif_record_map.batch_id AND j.record_id=umif_record_map.source_record_id AND j.status='running')")
        connection.execute("UPDATE knowledge_delivery_jobs SET status='failed', error_code='DELIVERY_INTERRUPTED', error_message='Delivery stopped before it started; retry.' WHERE status='queued'")
        connection.execute("UPDATE knowledge_delivery_jobs SET status='unknown', error_code='DELIVERY_INTERRUPTED', error_message='Delivery outcome is unknown; reconcile before retry.' WHERE status IN ('running','reconciling')")
    app.state.everos_adapter = EverOSHttpAdapter(
        settings.everos_base_url, timeout_seconds=settings.everos_timeout_seconds
    )
    configure_gateway(app, store, app.state.everos_adapter)
    install_gateway_integration(app)
    start_gateway_outbox_worker(app)
    app.state.owner_security = OwnerSecurity(settings.data_dir, store=store)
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
    for job_id in app.state.import_jobs.recover():
        import_jobs.launch_job(app, job_id)
    try:
        yield
    finally:
        await stop_gateway_outbox_worker(app)
        from .tenancy import manager
        await manager(app).close()
        chat_tasks = list(app.state.agent_chat_tasks)
        for task in chat_tasks:
            task.cancel()
        if chat_tasks:
            await asyncio.gather(*chat_tasks, return_exceptions=True)
        await app.state.agent_runtime.close()
        export_tasks = list(app.state.knowledge_export_tasks)
        for task in export_tasks:
            task.cancel()
        if export_tasks:
            await asyncio.gather(*export_tasks, return_exceptions=True)
        delivery_tasks = list(app.state.knowledge_delivery_tasks)
        for task in delivery_tasks:
            task.cancel()
        if delivery_tasks:
            await asyncio.gather(*delivery_tasks, return_exceptions=True)
        extraction_tasks = list(app.state.extraction_tasks)
        for task in extraction_tasks:
            task.cancel()
        if extraction_tasks:
            await asyncio.gather(*extraction_tasks, return_exceptions=True)
        # Wait for workers; cancelling to_thread cannot stop filesystem writes.
        tasks = list(app.state.import_job_tasks.values())
        if tasks:
            app.state.import_jobs.stopping.set()
            await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(
    title="MEMO Vault Local API",
    version="0.1.0",
    description="Local-first MEMO Vault import and archival API.",
    lifespan=lifespan,
)
for route in (
    system.router,
    projects.router,
    imports.router,
    candidates.router,
    memories.router,
):
    app.include_router(route, prefix="/api/v1")
app.include_router(exports.router, prefix="/api/v1")

app.include_router(import_jobs.router, prefix="/api/v1")
app.include_router(claude_content.router, prefix="/api/v1")
app.include_router(knowledge_exports.router, prefix="/api/v1")

app.include_router(grants.router, prefix="/api/v1")
app.include_router(billing.router, prefix="/api/v1")
app.include_router(agent_chat.router, prefix="/api/v1")
app.include_router(agent_chat.plugin_router, prefix="/api/v1")
app.include_router(plugin_ingest.router, prefix="/api/v1")
app.include_router(data_vault_export.router, prefix="/api/v1")
app.include_router(gateway_integration_router, prefix="/api/v1")
app.add_middleware(ClaudeLocalUploadLimitMiddleware)
install_owner_security(app)
app.add_middleware(GatewayOnlyDirectAccessMiddleware)
# Outermost middleware: handle CORS preflight and response headers strictly for Chrome extensions.
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^chrome-extension://[a-z0-9-]+$",
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Memo-Plugin-Client"],
)
