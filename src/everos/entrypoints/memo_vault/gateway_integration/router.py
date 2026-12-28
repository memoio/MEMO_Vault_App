"""Vault 私有 Gateway 接入适配层 8 个 HTTP 端点路由（/api/v1/integrations/gateway/*）。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, FastAPI, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from .canonical import utc_now_rfc3339
from .config import GatewayIntegrationConfig, load_gateway_config
from .dispatcher import GatewayDispatcher, build_capabilities
from .gateway_client import GatewayEventOutboxWorker, GatewayServiceClient
from .jwt_auth import GatewayAuthenticator
from .schemas import (
    AuthorizationRequest,
    ExecuteRequest,
    GatewayContractError,
    HealthDependency,
    HealthResponse,
)
from .store import GatewayIntegrationStore

router = APIRouter(
    prefix="/integrations/gateway",
    tags=["memo-vault-gateway-integration"],
)


def _runtime(
    request: Request,
) -> tuple[
    GatewayIntegrationConfig,
    GatewayIntegrationStore,
    GatewayAuthenticator,
    GatewayDispatcher,
]:
    app = request.app
    config: GatewayIntegrationConfig | None = getattr(
        app.state, "gateway_integration_config", None
    )
    if config is None:
        config = load_gateway_config()
    if not config.enabled:
        raise GatewayContractError(
            status_code=404,
            code="NOT_FOUND",
            message="Gateway integration adapter is not enabled.",
        )

    store: GatewayIntegrationStore | None = getattr(
        app.state, "gateway_integration_store", None
    )
    if store is None or store.root_store is not app.state.vault_store:
        store = GatewayIntegrationStore(app.state.vault_store)
        store.initialize()
        app.state.gateway_integration_store = store

    authenticator: GatewayAuthenticator | None = getattr(
        app.state, "gateway_integration_auth", None
    )
    if (
        authenticator is None
        or authenticator.config != config
        or authenticator.store is not store
    ):
        authenticator = GatewayAuthenticator(config, store)
        app.state.gateway_integration_auth = authenticator

    dispatcher: GatewayDispatcher | None = getattr(
        app.state, "gateway_integration_dispatcher", None
    )
    if (
        dispatcher is None
        or dispatcher.config != config
        or dispatcher.store is not store
    ):
        dispatcher = GatewayDispatcher(root_app=app, config=config, store=store)
        app.state.gateway_integration_dispatcher = dispatcher

    return config, store, authenticator, dispatcher


def _error_response(exc: GatewayContractError, request: Request) -> JSONResponse:
    req_id = (
        exc.request_id or (request.headers.get("x-request-id") or "").strip() or None
    )
    headers = {"Cache-Control": "private, no-store"}
    if req_id:
        headers["X-Request-ID"] = req_id
    return JSONResponse(
        content=exc.to_payload(fallback_request_id=req_id),
        status_code=exc.status_code,
        headers=headers,
    )


def _parse_json_model(model_cls: type[Any], raw_body: bytes, request_id: str) -> Any:
    try:
        parsed_json = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise GatewayContractError(
            status_code=400,
            code="INVALID_ARGUMENTS",
            message="Request body must be valid UTF-8 JSON.",
            request_id=request_id,
        ) from exc
    try:
        return model_cls.model_validate(parsed_json)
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
            message="Request payload failed v1 contract validation.",
            request_id=request_id,
            field_errors=field_errors,
        ) from exc


def install_gateway_integration(
    app: FastAPI, *, config: GatewayIntegrationConfig | None = None
) -> None:
    """在 FastAPI 实例上绑定配置并初始化适配层表结构（测试可显式注入配置）。"""
    resolved = config or load_gateway_config()
    app.state.gateway_integration_config = resolved
    if resolved.enabled and hasattr(app.state, "vault_store"):
        store = GatewayIntegrationStore(app.state.vault_store)
        store.initialize()
        app.state.gateway_integration_store = store
        app.state.gateway_integration_auth = GatewayAuthenticator(resolved, store)
        app.state.gateway_integration_dispatcher = GatewayDispatcher(
            root_app=app, config=resolved, store=store
        )


def start_gateway_outbox_worker(app: FastAPI) -> asyncio.Task[None] | None:
    """仅当适配层已开启且配置了出站 Gateway 凭据时启动 Outbox 后台协程。"""
    config: GatewayIntegrationConfig | None = getattr(
        app.state, "gateway_integration_config", None
    )
    store: GatewayIntegrationStore | None = getattr(
        app.state, "gateway_integration_store", None
    )
    if (
        config is None
        or store is None
        or not config.enabled
        or not config.gateway_internal_base
        or not config.service_private_key_path
        or not config.service_client_id
    ):
        return None
    client: GatewayServiceClient | None = getattr(
        app.state, "gateway_service_client", None
    )
    if client is None:
        client = GatewayServiceClient(config)
        app.state.gateway_service_client = client
    stop_event = asyncio.Event()
    worker = GatewayEventOutboxWorker(store, client)
    task = asyncio.create_task(worker.run_loop(stop_event))
    app.state.gateway_outbox_stop_event = stop_event
    app.state.gateway_outbox_task = task
    return task


async def stop_gateway_outbox_worker(app: FastAPI) -> None:
    """优雅停止 Outbox 后台协程并释放出站客户端。"""
    stop_event: asyncio.Event | None = getattr(
        app.state, "gateway_outbox_stop_event", None
    )
    if stop_event is not None:
        stop_event.set()
    task: asyncio.Task[None] | None = getattr(app.state, "gateway_outbox_task", None)
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        app.state.gateway_outbox_task = None
    app.state.gateway_outbox_stop_event = None
    client: GatewayServiceClient | None = getattr(
        app.state, "gateway_service_client", None
    )
    if client is not None and hasattr(client, "aclose"):
        await client.aclose()


@router.get("/health")
async def gateway_health(request: Request) -> Response:
    try:
        config, store, auth, _ = _runtime(request)
        claims = await auth.verify_request(
            request,
            allowed_phases={"reconcile"},
            raw_body=b"",
            require_contract_header=False,
            require_request_id_header=False,
            consume_jti=False,
        )
        if claims.actor_type != "service":
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Health probe requires Gateway service identity.",
                request_id=claims.request_id,
            )

        storage_ok = True
        try:
            with store.root_store.connect() as db:
                db.execute("SELECT 1").fetchone()
        except Exception:
            storage_ok = False

        status = "healthy" if storage_ok else "unavailable"
        payload = HealthResponse(
            service_version=config.service_version,
            status=status,
            ready=storage_ok,
            checked_at=utc_now_rfc3339(),
            dependencies=[
                HealthDependency(
                    name="storage",
                    status="healthy" if storage_ok else "unavailable",
                )
            ],
        )
        return JSONResponse(
            content=payload.model_dump(),
            status_code=200 if storage_ok else 503,
            headers={
                "Cache-Control": "private, no-store",
                "X-Request-ID": claims.request_id,
            },
        )
    except GatewayContractError as exc:
        return _error_response(exc, request)


@router.get("/capabilities")
async def gateway_capabilities(
    request: Request, contract_version: str | None = Query(default=None)
) -> Response:
    try:
        config, _, auth, _ = _runtime(request)
        claims = await auth.verify_request(
            request,
            allowed_phases={"reconcile"},
            raw_body=b"",
            require_contract_header=False,
            require_request_id_header=False,
            consume_jti=False,
        )
        if claims.actor_type != "service":
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Capabilities discovery requires Gateway service identity.",
                request_id=claims.request_id,
            )
        if contract_version is not None and contract_version != "1":
            raise GatewayContractError(
                status_code=422,
                code="UNSUPPORTED_CONTRACT_VERSION",
                message="Only contract_version='1' is supported.",
                request_id=claims.request_id,
            )
        caps = build_capabilities(config)
        return JSONResponse(
            content=caps.model_dump(exclude_none=True),
            status_code=200,
            headers={
                "Cache-Control": "private, no-store",
                "X-Request-ID": claims.request_id,
            },
        )
    except GatewayContractError as exc:
        return _error_response(exc, request)


@router.post("/authorize")
async def gateway_authorize(request: Request) -> Response:
    try:
        _, _, auth, dispatcher = _runtime(request)
        raw_body = await request.body()
        claims = await auth.verify_request(
            request,
            allowed_phases={"authorize"},
            raw_body=raw_body,
            require_contract_header=True,
            require_request_id_header=True,
            consume_jti=True,
        )
        auth_req = _parse_json_model(AuthorizationRequest, raw_body, claims.request_id)
        decision = dispatcher.authorize(claims, auth_req)
        return JSONResponse(
            content=decision.model_dump(),
            status_code=200,
            headers={
                "Cache-Control": "private, no-store",
                "X-Request-ID": claims.request_id,
            },
        )
    except GatewayContractError as exc:
        return _error_response(exc, request)


@router.post("/requests")
async def gateway_execute_request(request: Request) -> Response:
    try:
        _, _, auth, dispatcher = _runtime(request)
        raw_body = await request.body()
        claims = await auth.verify_request(
            request,
            allowed_phases={"execute"},
            raw_body=raw_body,
            require_contract_header=True,
            require_request_id_header=True,
            consume_jti=True,
        )
        exec_req = _parse_json_model(ExecuteRequest, raw_body, claims.request_id)
        http_status, response = await dispatcher.execute(claims, exec_req)
        return JSONResponse(
            content=response.model_dump(),
            status_code=http_status,
            headers={
                "Cache-Control": "private, no-store",
                "X-Request-ID": claims.request_id,
            },
        )
    except GatewayContractError as exc:
        return _error_response(exc, request)


@router.get("/requests/{request_id}")
async def gateway_get_request(request_id: str, request: Request) -> Response:
    try:
        _, _, auth, dispatcher = _runtime(request)
        claims = await auth.verify_request(
            request,
            allowed_phases={"reconcile", "execute", "deliver"},
            raw_body=b"",
            require_contract_header=True,
            require_request_id_header=False,
            consume_jti=True,
        )
        view = dispatcher.get_request_view(claims, request_id)
        return JSONResponse(
            content=view.model_dump(),
            status_code=200,
            headers={
                "Cache-Control": "private, no-store",
                "X-Request-ID": request_id,
            },
        )
    except GatewayContractError as exc:
        return _error_response(exc, request)


@router.get("/receipts/{receipt_id}")
async def gateway_get_receipt(
    receipt_id: str,
    request: Request,
    revision: int | None = Query(default=None, ge=1),
) -> Response:
    try:
        _, _, auth, dispatcher = _runtime(request)
        claims = await auth.verify_request(
            request,
            allowed_phases={"reconcile"},
            raw_body=b"",
            require_contract_header=True,
            require_request_id_header=False,
            consume_jti=True,
        )
        receipt = dispatcher.get_receipt_view(claims, receipt_id, revision)
        return JSONResponse(
            content=receipt.model_dump(),
            status_code=200,
            headers={
                "Cache-Control": "private, no-store",
                "X-Request-ID": receipt.request_id,
            },
        )
    except GatewayContractError as exc:
        return _error_response(exc, request)


@router.get("/requests/{request_id}/result")
async def gateway_get_result(request_id: str, request: Request) -> Response:
    try:
        _, _, auth, dispatcher = _runtime(request)
        claims = await auth.verify_request(
            request,
            allowed_phases={"deliver"},
            raw_body=b"",
            require_contract_header=True,
            require_request_id_header=False,
            consume_jti=True,
        )
        body_bytes, media_type, headers = dispatcher.get_delivery_result(
            claims, request_id
        )
        return Response(
            content=body_bytes,
            status_code=200,
            media_type=media_type,
            headers=headers,
        )
    except GatewayContractError as exc:
        return _error_response(exc, request)


@router.get("/requests/{request_id}/stream")
async def gateway_get_stream(request_id: str, request: Request) -> Response:
    try:
        _, store, auth, dispatcher = _runtime(request)
        claims = await auth.verify_request(
            request,
            allowed_phases={"deliver"},
            raw_body=b"",
            require_contract_header=True,
            require_request_id_header=False,
            consume_jti=True,
        )
        # 复核请求归属
        dispatcher.get_request_view(claims, request_id)

        last_event_id_raw = (request.headers.get("last-event-id") or "").strip()
        after_seq = 0
        if last_event_id_raw:
            try:
                after_seq = max(0, int(last_event_id_raw))
            except ValueError as exc:
                raise GatewayContractError(
                    status_code=409,
                    code="STREAM_CURSOR_EXPIRED",
                    message="Invalid Last-Event-ID header.",
                    request_id=request_id,
                ) from exc

        events = store.list_stream_events(request_id, after_sequence=after_seq)
        if not events:
            if after_seq == 0 or not store.list_stream_events(
                request_id, after_sequence=0
            ):
                raise GatewayContractError(
                    status_code=404,
                    code="STREAM_NOT_FOUND",
                    message="No active or archived stream found for this request.",
                    request_id=request_id,
                )

        async def _iter_sse():
            for ev in events:
                frame = json.dumps(
                    ev["payload"], ensure_ascii=False, separators=(",", ":")
                )
                yield f"id: {ev['sequence']}\nevent: {ev['event_type']}\ndata: {frame}\n\n"

        return StreamingResponse(
            _iter_sse(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "private, no-store",
                "X-Request-ID": request_id,
            },
        )
    except GatewayContractError as exc:
        return _error_response(exc, request)
