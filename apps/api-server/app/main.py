from collections.abc import AsyncIterator
import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.responses import FileResponse
from pydantic import ValidationError

from app.auth.tickets import ticket_store
from app.config import get_settings
from app.routes.browser import router as browser_router
from app.routes.clipboard import router as clipboard_router
from app.routes.files import router as files_router
from app.routes.health import router as health_router
from app.routes.runtime import router as runtime_router
from app.routes.session import router as session_router
from app.routes.sandboxes import router as sandbox_router
from app.routes.state import router as state_router
from app.services.docker_adapter import docker_adapter
from app.services.registry import registry
from app.services.lifecycle import lifecycle_service
from app.models.sandbox import BrowserEngine, SandboxStatus

logger = logging.getLogger(__name__)


def _error_response(status_code: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"code": status_code, "message": message, "data": None})


def _format_validation_error(exc: RequestValidationError) -> str:
    issues: list[str] = []
    for error in exc.errors():
        loc = ".".join(str(part) for part in error.get("loc", []) if part != "body")
        label = loc or "request"
        issues.append(f"{label}: {error.get('msg', 'invalid value')}")
    return "; ".join(issues) or "request validation failed; check the request body and query parameters"


def _format_pydantic_validation_error(exc: ValidationError) -> str:
    issues: list[str] = []
    for error in exc.errors():
        loc = ".".join(str(part) for part in error.get("loc", []))
        label = loc or "value"
        issues.append(f"{label}: {error.get('msg', 'invalid value')}")
    return "; ".join(issues) or "validation failed"


def _reconcile_runtime_state() -> None:
    known_sandbox_ids = {sandbox.id for sandbox in registry.all()}
    for container in docker_adapter.list_managed_container_refs():
        sandbox_id = container.sandbox_id
        if sandbox_id not in known_sandbox_ids:
            docker_adapter.remove_container(container.container_id)
            continue

        sandbox = registry.get(sandbox_id)
        if sandbox is None:
            docker_adapter.remove_container(container.container_id)
            continue

        if not docker_adapter.container_exists(container.container_id):
            docker_adapter.remove_container(container.container_id)
            continue

        sandbox.container_id = container.container_id
        sandbox.runtime.host = docker_adapter.inspect_container_ip(container.container_id) or "127.0.0.1"
        sandbox.status = SandboxStatus.STARTING if sandbox.browser_engine != BrowserEngine.CHROMIUM else SandboxStatus.RUNNING
        sandbox.metadata.pop("runtime_error", None)
        registry.put(sandbox)


async def _ticket_prune_loop() -> None:
    while True:
        await asyncio.sleep(120)
        ticket_store.prune()


def _check_container_health() -> None:
    for sandbox in registry.all():
        if sandbox.status != SandboxStatus.RUNNING:
            continue
        container_id = sandbox.container_id
        if not container_id:
            continue
        sandbox_id = sandbox.id
        expected_epoch = lifecycle_service.current_epoch(sandbox_id)
        engine_snapshot = sandbox.browser_engine
        if not docker_adapter.container_exists(container_id):
            lifecycle_service._apply_health_degraded_unlocked(
                sandbox_id,
                expected_container_id=container_id,
                expected_epoch=expected_epoch,
                error_message="container exited unexpectedly",
                allowed_statuses={SandboxStatus.RUNNING},
            )
        elif engine_snapshot == BrowserEngine.CLOAKBROWSER:
            error = lifecycle_service.probe_cloak_health(container_id)
            if error is not None:
                lifecycle_service._apply_health_degraded_unlocked(
                    sandbox_id,
                    expected_container_id=container_id,
                    expected_epoch=expected_epoch,
                    error_message=error,
                    allowed_statuses={SandboxStatus.RUNNING},
                )
        elif engine_snapshot == BrowserEngine.CAMOUFOX:
            error = lifecycle_service.probe_camoufox_health(container_id)
            if error is not None:
                lifecycle_service._apply_health_degraded_unlocked(
                    sandbox_id,
                    expected_container_id=container_id,
                    expected_epoch=expected_epoch,
                    error_message=error,
                    allowed_statuses={SandboxStatus.RUNNING},
                )
        elif engine_snapshot == BrowserEngine.FINGERPRINT_CHROMIUM:
            error = lifecycle_service.probe_fingerprint_chromium_health(sandbox)
            if error is not None:
                lifecycle_service._apply_health_degraded_unlocked(
                    sandbox_id,
                    expected_container_id=container_id,
                    expected_epoch=expected_epoch,
                    error_message=error,
                    allowed_statuses={SandboxStatus.RUNNING},
                )


async def _check_container_health_async() -> None:
    for sandbox in registry.all():
        if sandbox.status != SandboxStatus.RUNNING:
            continue
        container_id = sandbox.container_id
        if not container_id:
            continue
        sandbox_id = sandbox.id
        expected_epoch = lifecycle_service.current_epoch(sandbox_id)
        engine_snapshot = sandbox.browser_engine
        if not await asyncio.to_thread(docker_adapter.container_exists, container_id):
            await lifecycle_service.apply_health_degraded(
                sandbox_id,
                expected_container_id=container_id,
                expected_epoch=expected_epoch,
                error_message="container exited unexpectedly",
                allowed_statuses={SandboxStatus.RUNNING},
            )
        elif engine_snapshot == BrowserEngine.CLOAKBROWSER:
            error = await asyncio.to_thread(lifecycle_service.probe_cloak_health, container_id)
            if error is not None:
                await lifecycle_service.apply_health_degraded(
                    sandbox_id,
                    expected_container_id=container_id,
                    expected_epoch=expected_epoch,
                    error_message=error,
                    allowed_statuses={SandboxStatus.RUNNING},
                )
        elif engine_snapshot == BrowserEngine.CAMOUFOX:
            error = await asyncio.to_thread(lifecycle_service.probe_camoufox_health, container_id)
            if error is not None:
                await lifecycle_service.apply_health_degraded(
                    sandbox_id,
                    expected_container_id=container_id,
                    expected_epoch=expected_epoch,
                    error_message=error,
                    allowed_statuses={SandboxStatus.RUNNING},
                )
        elif engine_snapshot == BrowserEngine.FINGERPRINT_CHROMIUM:
            error = await lifecycle_service.probe_fingerprint_chromium_health_async(sandbox)
            if error is not None:
                await lifecycle_service.apply_health_degraded(
                    sandbox_id,
                    expected_container_id=container_id,
                    expected_epoch=expected_epoch,
                    error_message=error,
                    allowed_statuses={SandboxStatus.RUNNING},
                )


async def _container_health_loop() -> None:
    while True:
        await asyncio.sleep(120)
        await _check_container_health_async()


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if settings.admin_auth_token == "dev-admin-token":
        logger.warning(
            "VERGE_ADMIN_AUTH_TOKEN is set to the default insecure value; "
            "set a strong secret before exposing this service."
        )
    if settings.ticket_secret == "ticket-secret":
        logger.warning(
            "VERGE_TICKET_SECRET is set to the default insecure value; "
            "set a random 32+ character string before exposing this service."
        )
    registry.load_from_disk(
        settings.sandbox_base_dir,
        workspace_subdir=settings.workspace_subdir,
        downloads_subdir=settings.downloads_subdir,
        uploads_subdir=settings.uploads_subdir,
        browser_profile_subdir=settings.browser_profile_subdir,
    )
    await asyncio.to_thread(_reconcile_runtime_state)
    for sandbox in registry.all():
        if sandbox.browser_engine != BrowserEngine.CHROMIUM and sandbox.status == SandboxStatus.STARTING:
            lifecycle_service._schedule_readiness_probe(sandbox.id, timeout_sec=settings.sandbox_start_timeout_sec)
    prune_task = asyncio.create_task(_ticket_prune_loop())
    health_task = asyncio.create_task(_container_health_loop())
    try:
        yield
    finally:
        for sandbox_id in tuple(lifecycle_service._readiness_tasks):
            lifecycle_service._cancel_readiness_task(sandbox_id)
        prune_task.cancel()
        health_task.cancel()
        with suppress(asyncio.CancelledError):
            await prune_task
        with suppress(asyncio.CancelledError):
            await health_task


def _configure_admin_routes(app: FastAPI, admin_static_dir: Path) -> None:
    index_file = admin_static_dir / "index.html"
    if not index_file.is_file():
        return

    admin_root = admin_static_dir.resolve()

    def _resolve_asset_path(asset_path: str) -> Path:
        resolved = (admin_root / asset_path).resolve()
        try:
            resolved.relative_to(admin_root)
        except ValueError as exc:
            raise HTTPException(status_code=404) from exc
        return resolved

    @app.get("/admin", include_in_schema=False)
    async def admin_index() -> FileResponse:
        return FileResponse(index_file)

    @app.get("/admin/", include_in_schema=False)
    async def admin_index_with_slash() -> FileResponse:
        return FileResponse(index_file)

    @app.get("/admin/{asset_path:path}", include_in_schema=False)
    async def admin_asset_or_index(asset_path: str) -> FileResponse:
        resolved = _resolve_asset_path(asset_path)
        if resolved.is_file():
            return FileResponse(resolved)
        return FileResponse(index_file)


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)

    @app.exception_handler(HTTPException)
    async def http_exception_handler(_, exc: HTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, str) else "request failed; inspect the response payload for details"
        return _error_response(exc.status_code, detail)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(_, exc: RequestValidationError) -> JSONResponse:
        return _error_response(422, _format_validation_error(exc))

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        if isinstance(exc, ValidationError):
            logger.error(
                "unhandled validation error on %s %s: %s",
                request.method,
                request.url.path,
                _format_pydantic_validation_error(exc),
            )
        elif request.url.path.endswith("/state"):
            logger.error(
                "unhandled state error on %s %s: %s",
                request.method,
                request.url.path,
                type(exc).__name__,
            )
        else:
            logger.exception("unhandled server error", exc_info=exc)
        return _error_response(500, "internal server error")

    _configure_admin_routes(app, settings.admin_static_dir)
    app.include_router(health_router)
    app.include_router(runtime_router)
    app.include_router(sandbox_router)
    app.include_router(browser_router)
    app.include_router(clipboard_router)
    app.include_router(session_router)
    app.include_router(files_router)
    app.include_router(state_router)
    return app


app = create_app()
