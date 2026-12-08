from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import re
import secrets
import shutil
import subprocess

from fastapi import HTTPException, status

from app.config import get_settings
from app.models.sandbox import BrowserEngine, SandboxKind, RuntimeEndpoint, SandboxRecord, SandboxStatus, runtime_endpoint_for_kind, utcnow
from app.schemas.sandbox import CreateSandboxRequest, UpdateSandboxRequest
from app.services.browser import browser_service
from app.services.docker_adapter import docker_adapter
from app.services.engines import camoufox_unavailable_reason, cloak_unavailable_reason, fingerprint_chromium_unavailable_reason
from app.services.registry import registry
import httpx

ALIAS_PATTERN = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9_-]{0,62})$")
logger = logging.getLogger(__name__)


class SandboxLifecycleService:
    display_error_key = "display_error"
    session_error_key = "session_error"

    def __init__(self) -> None:
        self._readiness_tasks: dict[str, asyncio.Task[None]] = {}
        self._sandbox_locks: dict[str, asyncio.Lock] = {}
        self._lock_owner: dict[str, asyncio.Task[object] | None] = {}
        self._state_epoch: dict[str, int] = {}
        self._reserved_aliases: set[str] = set()

    def _lock_for(self, canonical_id: str) -> asyncio.Lock:
        lock = self._sandbox_locks.get(canonical_id)
        if lock is None:
            lock = asyncio.Lock()
            self._sandbox_locks[canonical_id] = lock
        return lock

    @asynccontextmanager
    async def _acquire_sandbox_lock(self, canonical_id: str):
        task = asyncio.current_task()
        if task is not None and self._lock_owner.get(canonical_id) is task:
            yield
            return
        async with self._lock_for(canonical_id):
            self._lock_owner[canonical_id] = task
            try:
                yield
            finally:
                if self._lock_owner.get(canonical_id) is task:
                    self._lock_owner.pop(canonical_id, None)

    def current_epoch(self, canonical_id: str) -> int:
        return self._state_epoch.get(canonical_id, 0)

    def _bump_epoch(self, canonical_id: str) -> int:
        next_epoch = self._state_epoch.get(canonical_id, 0) + 1
        self._state_epoch[canonical_id] = next_epoch
        return next_epoch

    async def create(self, req: CreateSandboxRequest) -> SandboxRecord:
        settings = get_settings()
        if req.browser_engine == BrowserEngine.CLOAKBROWSER:
            reason = cloak_unavailable_reason(req.kind)
            if reason:
                raise HTTPException(status_code=409, detail=reason)
        if req.browser_engine == BrowserEngine.CAMOUFOX:
            reason = camoufox_unavailable_reason()
            if reason:
                raise HTTPException(status_code=409, detail=reason)
        if req.browser_engine == BrowserEngine.FINGERPRINT_CHROMIUM:
            reason = fingerprint_chromium_unavailable_reason(req.kind, image=req.image)
            if reason:
                raise HTTPException(status_code=409, detail=reason)
        sandbox_id = f"sb_{secrets.token_hex(6)}"
        alias = self._normalize_alias(req.alias, sandbox_id=None)
        if alias is not None:
            self._reserved_aliases.add(alias)
        try:
            root = (settings.sandbox_base_dir / sandbox_id).resolve()
            workspace = root / settings.workspace_subdir
            downloads = workspace / settings.downloads_subdir
            uploads = workspace / settings.uploads_subdir
            profile = workspace / settings.browser_profile_subdir
            for path in (downloads, uploads, profile):
                path.mkdir(parents=True, exist_ok=True)

            metadata = dict(req.metadata)
            container_id = None
            host = "127.0.0.1"
            status = SandboxStatus.FAILED
            image_name = req.image or (settings.camoufox_runtime_image if req.browser_engine == BrowserEngine.CAMOUFOX else settings.cloak_runtime_image_for_kind(req.kind) if req.browser_engine == BrowserEngine.CLOAKBROWSER else settings.runtime_image_for_kind(req.kind))
            runtime = runtime_endpoint_for_kind(req.kind)
            if await asyncio.to_thread(docker_adapter.is_available):
                if not await asyncio.to_thread(docker_adapter.image_exists, image_name):
                    metadata["runtime_error"] = f"runtime image '{image_name}' is not built locally"
                else:
                    create_kwargs = {}
                    if req.fingerprint_seed is not None:
                        create_kwargs["fingerprint_seed"] = req.fingerprint_seed
                    create_result = await asyncio.to_thread(
                        docker_adapter.create_container,
                        sandbox_id=sandbox_id,
                        kind=req.kind,
                        browser_engine=req.browser_engine,
                        workspace_dir=workspace,
                        width=req.width,
                        height=req.height,
                        default_url=req.default_url,
                        image=req.image,
                        timezone=req.timezone,
                        locale=req.locale,
                        enable_gpu=req.enable_gpu,
                        http_proxy=req.http_proxy,
                        https_proxy=req.https_proxy,
                        no_proxy=req.no_proxy,
                        **create_kwargs,
                    )
                    container_id = create_result.container_id
                    host = create_result.host
                    if container_id is None:
                        metadata["runtime_error"] = create_result.error or "sandbox container failed to start"
                    status = SandboxStatus.STARTING if container_id else SandboxStatus.FAILED
            else:
                metadata["runtime_error"] = "docker daemon unavailable"

            sandbox = SandboxRecord(
                id=sandbox_id,
                alias=alias,
                kind=req.kind,
                browser_engine=req.browser_engine,
                fingerprint_seed=req.fingerprint_seed,
                status=status,
                updated_at=utcnow(),
                last_active_at=utcnow(),
                width=req.width,
                height=req.height,
                timezone=req.timezone,
                locale=req.locale,
                enable_gpu=req.enable_gpu,
                image=image_name if req.browser_engine != BrowserEngine.CHROMIUM else req.image,
                http_proxy=req.http_proxy,
                https_proxy=req.https_proxy,
                no_proxy=req.no_proxy,
                workspace_dir=workspace,
                downloads_dir=downloads,
                uploads_dir=uploads,
                browser_profile_dir=profile,
                container_id=container_id,
                runtime=RuntimeEndpoint(
                    host=host,
                    cdp_port=runtime.cdp_port,
                    session_port=runtime.session_port,
                    display=runtime.display,
                    browser_debug_port=runtime.browser_debug_port,
                ),
                metadata=metadata,
            )
            self._bump_epoch(sandbox_id)
            registry.put(sandbox)
        finally:
            if alias is not None:
                self._reserved_aliases.discard(alias)
        if container_id:
            if req.kind == SandboxKind.XPRA:
                self._schedule_readiness_probe(sandbox_id, timeout_sec=settings.sandbox_start_timeout_sec)
            else:
                await self._wait_until_ready(sandbox_id, timeout_sec=settings.sandbox_start_timeout_sec)
        return registry.get(sandbox_id) or sandbox

    def update(self, sandbox_id: str, req: UpdateSandboxRequest) -> SandboxRecord | None:
        sandbox = registry.get(sandbox_id) or registry.get_by_alias(sandbox_id)
        if sandbox is None:
            return None
        if req.alias is not None:
            sandbox.alias = self._normalize_alias(req.alias, sandbox_id=sandbox.id)
        if req.metadata is not None:
            sandbox.metadata = dict(req.metadata)
        sandbox.updated_at = utcnow()
        sandbox.last_active_at = sandbox.updated_at
        registry.put(sandbox)
        return sandbox

    async def update_async(self, sandbox_id: str, req: UpdateSandboxRequest) -> SandboxRecord | None:
        sandbox = registry.get(sandbox_id) or registry.get_by_alias(sandbox_id)
        if sandbox is None:
            return None
        canonical_id = sandbox.id
        async with self._acquire_sandbox_lock(canonical_id):
            current = registry.get(canonical_id)
            if current is None:
                return None
            if req.alias is not None:
                current.alias = self._normalize_alias(req.alias, sandbox_id=current.id)
            if req.metadata is not None:
                current.metadata = dict(req.metadata)
            current.updated_at = utcnow()
            current.last_active_at = current.updated_at
            registry.put(current)
            return current

    def destroy(self, sandbox_id: str) -> bool:
        sandbox = registry.get(sandbox_id) or registry.get_by_alias(sandbox_id)
        if sandbox is None:
            return False
        self._bump_epoch(sandbox.id)
        self._cancel_readiness_task(sandbox.id)
        self._remove_runtime(sandbox)
        sandbox = registry.remove(sandbox.id)
        if sandbox is None:
            return False
        self._bump_epoch(sandbox.id)
        root = sandbox.workspace_dir.parent
        if root.exists():
            shutil.rmtree(root, ignore_errors=True)
        return True

    async def destroy_async(self, sandbox_id: str) -> bool:
        sandbox = registry.get(sandbox_id) or registry.get_by_alias(sandbox_id)
        if sandbox is None:
            return False
        canonical_id = sandbox.id
        async with self._acquire_sandbox_lock(canonical_id):
            if registry.get(canonical_id) is None:
                return False
            self._bump_epoch(canonical_id)
            self._cancel_readiness_task(canonical_id)
            return await asyncio.to_thread(self.destroy, canonical_id)

    def pause(self, sandbox_id: str) -> bool:
        sandbox = registry.get(sandbox_id) or registry.get_by_alias(sandbox_id)
        if sandbox is None:
            return False
        self._bump_epoch(sandbox.id)
        self._cancel_readiness_task(sandbox.id)
        self._remove_runtime(sandbox)
        sandbox.container_id = None
        sandbox.status = SandboxStatus.STOPPED
        sandbox.updated_at = utcnow()
        sandbox.last_active_at = sandbox.updated_at
        runtime = runtime_endpoint_for_kind(sandbox.kind)
        sandbox.runtime.host = "127.0.0.1"
        sandbox.runtime.session_port = runtime.session_port
        sandbox.runtime.display = runtime.display
        sandbox.runtime.cdp_port = runtime.cdp_port
        sandbox.runtime.browser_debug_port = runtime.browser_debug_port
        sandbox.metadata.pop("runtime_error", None)
        sandbox.metadata.pop(self.display_error_key, None)
        sandbox.metadata.pop(self.session_error_key, None)
        sandbox.metadata.pop("xpra_error", None)
        self._bump_epoch(sandbox.id)
        registry.put(sandbox)
        return True

    async def pause_async(self, sandbox_id: str) -> bool:
        sandbox = registry.get(sandbox_id) or registry.get_by_alias(sandbox_id)
        if sandbox is None:
            return False
        canonical_id = sandbox.id
        async with self._acquire_sandbox_lock(canonical_id):
            if registry.get(canonical_id) is None:
                return False
            self._bump_epoch(canonical_id)
            self._cancel_readiness_task(canonical_id)
            return await asyncio.to_thread(self.pause, canonical_id)

    async def resume(self, sandbox_id: str) -> bool:
        sandbox = registry.get(sandbox_id) or registry.get_by_alias(sandbox_id)
        if sandbox is None:
            return False
        canonical_id = sandbox.id
        async with self._acquire_sandbox_lock(canonical_id):
            sandbox = registry.get(canonical_id)
            if sandbox is None or sandbox.status not in {SandboxStatus.STOPPED, SandboxStatus.FAILED}:
                return False
            self._cancel_readiness_task(canonical_id)
            self._bump_epoch(canonical_id)
            if sandbox.browser_engine == BrowserEngine.CAMOUFOX:
                reason = await asyncio.to_thread(camoufox_unavailable_reason, image=sandbox.image)
                if reason:
                    raise HTTPException(status_code=409, detail=reason)
                if sandbox.container_id:
                    await asyncio.to_thread(self._remove_runtime, sandbox)
                    sandbox.container_id = None
            if sandbox.browser_engine == BrowserEngine.CLOAKBROWSER:
                reason = await asyncio.to_thread(cloak_unavailable_reason, sandbox.kind, image=sandbox.image)
                if reason:
                    raise HTTPException(status_code=409, detail=reason)
                if sandbox.container_id:
                    await asyncio.to_thread(self._remove_runtime, sandbox)
                    sandbox.container_id = None
            if sandbox.browser_engine == BrowserEngine.FINGERPRINT_CHROMIUM:
                reason = await asyncio.to_thread(fingerprint_chromium_unavailable_reason, sandbox.kind, image=sandbox.image)
                if reason:
                    raise HTTPException(status_code=409, detail=reason)
            if not await asyncio.to_thread(docker_adapter.is_available):
                sandbox.status = SandboxStatus.FAILED
                sandbox.updated_at = utcnow()
                sandbox.metadata["runtime_error"] = "docker daemon unavailable"
                self._bump_epoch(canonical_id)
                registry.put(sandbox)
                return False
            settings = get_settings()
            image_name = sandbox.image or (settings.camoufox_runtime_image if sandbox.browser_engine == BrowserEngine.CAMOUFOX else settings.cloak_runtime_image_for_kind(sandbox.kind) if sandbox.browser_engine == BrowserEngine.CLOAKBROWSER else settings.runtime_image_for_kind(sandbox.kind))
            if not await asyncio.to_thread(docker_adapter.image_exists, image_name):
                sandbox.status = SandboxStatus.FAILED
                sandbox.updated_at = utcnow()
                sandbox.metadata["runtime_error"] = f"runtime image '{image_name}' is not built locally"
                self._bump_epoch(canonical_id)
                registry.put(sandbox)
                return False
            resume_kwargs = {}
            if sandbox.fingerprint_seed is not None:
                resume_kwargs["fingerprint_seed"] = sandbox.fingerprint_seed
            create_result = await asyncio.to_thread(
                docker_adapter.create_container,
                sandbox_id=sandbox.id,
                kind=sandbox.kind,
                browser_engine=sandbox.browser_engine,
                workspace_dir=sandbox.workspace_dir,
                width=sandbox.width,
                height=sandbox.height,
                default_url=None,
                image=sandbox.image,
                timezone=sandbox.timezone,
                locale=sandbox.locale,
                enable_gpu=sandbox.enable_gpu,
                http_proxy=sandbox.http_proxy,
                https_proxy=sandbox.https_proxy,
                no_proxy=sandbox.no_proxy,
                **resume_kwargs,
            )
            container_id = create_result.container_id
            host = create_result.host
            if not container_id:
                sandbox.status = SandboxStatus.FAILED
                sandbox.updated_at = utcnow()
                sandbox.metadata["runtime_error"] = create_result.error or "sandbox container failed to start"
                self._bump_epoch(canonical_id)
                registry.put(sandbox)
                return False
            sandbox.container_id = container_id
            sandbox.runtime.host = host
            sandbox.status = SandboxStatus.STARTING
            sandbox.updated_at = utcnow()
            sandbox.last_active_at = sandbox.updated_at
            sandbox.metadata.pop("runtime_error", None)
            sandbox.metadata.pop(self.display_error_key, None)
            sandbox.metadata.pop(self.session_error_key, None)
            sandbox.metadata.pop("xpra_error", None)
            self._bump_epoch(canonical_id)
            registry.put(sandbox)
            settings = get_settings()
            await self._wait_until_ready(sandbox.id, timeout_sec=settings.sandbox_start_timeout_sec)
            refreshed = registry.get(sandbox.id)
            return refreshed is not None and refreshed.status == SandboxStatus.RUNNING

    async def restart_browser(self, sandbox_id: str) -> bool:
        sandbox = registry.get(sandbox_id) or registry.get_by_alias(sandbox_id)
        if sandbox is None:
            return False
        canonical_id = sandbox.id
        async with self._acquire_sandbox_lock(canonical_id):
            sandbox = registry.get(canonical_id)
            if sandbox is None:
                return False
            self._cancel_readiness_task(canonical_id)
            self._bump_epoch(canonical_id)

            if sandbox.browser_engine == BrowserEngine.CAMOUFOX:
                reason = await asyncio.to_thread(camoufox_unavailable_reason, image=sandbox.image)
                if reason:
                    raise HTTPException(status_code=409, detail=reason)

            if sandbox.browser_engine == BrowserEngine.CLOAKBROWSER:
                reason = await asyncio.to_thread(cloak_unavailable_reason, sandbox.kind, image=sandbox.image)
                if reason:
                    raise HTTPException(status_code=409, detail=reason)

            if sandbox.browser_engine == BrowserEngine.FINGERPRINT_CHROMIUM:
                reason = await asyncio.to_thread(fingerprint_chromium_unavailable_reason, sandbox.kind, image=sandbox.image)
                if reason:
                    raise HTTPException(status_code=409, detail=reason)

            sandbox.status = SandboxStatus.STARTING
            sandbox.updated_at = utcnow()
            sandbox.last_active_at = sandbox.updated_at
            sandbox.metadata.pop("runtime_error", None)
            self._bump_epoch(canonical_id)
            registry.put(sandbox)

            # Check if container still exists, recreate if needed
            if sandbox.container_id and await asyncio.to_thread(docker_adapter.container_exists, sandbox.container_id):
                try:
                    if sandbox.browser_engine == BrowserEngine.CAMOUFOX:
                        await asyncio.to_thread(self._stop_camoufox, sandbox)
                        ok = await asyncio.to_thread(docker_adapter.restart_camoufox, sandbox.container_id)
                    elif sandbox.browser_engine == BrowserEngine.CLOAKBROWSER:
                        await asyncio.to_thread(self._stop_cloak, sandbox)
                        ok = await asyncio.to_thread(docker_adapter.start_cloak_browser, sandbox.container_id)
                    else:
                        ok = await asyncio.to_thread(docker_adapter.restart_browser, sandbox.container_id)
                except subprocess.TimeoutExpired:
                    sandbox.status = SandboxStatus.DEGRADED
                    sandbox.updated_at = utcnow()
                    sandbox.metadata["runtime_error"] = "Browser restart timed out; inspect the runtime controller and retry."
                    self._bump_epoch(canonical_id)
                    registry.put(sandbox)
                    return False
                if not ok:
                    sandbox.status = SandboxStatus.DEGRADED
                    sandbox.updated_at = utcnow()
                    sandbox.metadata["runtime_error"] = "Browser restart failed; inspect the runtime controller and retry."
                    self._bump_epoch(canonical_id)
                    registry.put(sandbox)
                    return False
            else:
                # Container is gone, create a new one
                if not await asyncio.to_thread(docker_adapter.is_available):
                    sandbox.status = SandboxStatus.FAILED
                    sandbox.updated_at = utcnow()
                    sandbox.metadata["runtime_error"] = "docker daemon unavailable"
                    self._bump_epoch(canonical_id)
                    registry.put(sandbox)
                    return False

                if sandbox.container_id:
                    await asyncio.to_thread(self._remove_runtime, sandbox)
                    sandbox.container_id = None

                restart_kwargs = {}
                if sandbox.fingerprint_seed is not None:
                    restart_kwargs["fingerprint_seed"] = sandbox.fingerprint_seed
                create_result = await asyncio.to_thread(
                    docker_adapter.create_container,
                    sandbox_id=sandbox.id,
                    kind=sandbox.kind,
                    browser_engine=sandbox.browser_engine,
                    workspace_dir=sandbox.workspace_dir,
                    width=sandbox.width,
                    height=sandbox.height,
                    default_url=None,
                    image=sandbox.image,
                    timezone=sandbox.timezone,
                    locale=sandbox.locale,
                    enable_gpu=sandbox.enable_gpu,
                    http_proxy=sandbox.http_proxy,
                    https_proxy=sandbox.https_proxy,
                    no_proxy=sandbox.no_proxy,
                    **restart_kwargs,
                )
                container_id = create_result.container_id
                host = create_result.host
                if not container_id:
                    sandbox.status = SandboxStatus.FAILED
                    sandbox.updated_at = utcnow()
                    sandbox.metadata["runtime_error"] = create_result.error or "sandbox container failed to start"
                    self._bump_epoch(canonical_id)
                    registry.put(sandbox)
                    return False

                sandbox.container_id = container_id
                sandbox.runtime.host = host
                self._bump_epoch(canonical_id)
                registry.put(sandbox)

            settings = get_settings()
            await self._wait_until_ready(sandbox.id, timeout_sec=settings.sandbox_start_timeout_sec)
            refreshed = registry.get(sandbox.id)
            return refreshed is not None and refreshed.status == SandboxStatus.RUNNING

    async def _wait_until_ready(self, sandbox_id: str, *, timeout_sec: int) -> None:
        initial = registry.get(sandbox_id)
        if initial is None:
            return
        expected_container_id = initial.container_id
        expected_epoch = self._state_epoch.get(sandbox_id, 0)

        def is_current(current: SandboxRecord | None) -> bool:
            return (
                current is not None
                and current.container_id == expected_container_id
                and self._state_epoch.get(sandbox_id, 0) == expected_epoch
                and current.status not in {SandboxStatus.STOPPED, SandboxStatus.FAILED}
            )

        try:
            deadline = asyncio.get_running_loop().time() + timeout_sec
            while asyncio.get_running_loop().time() < deadline:
                sandbox = registry.get(sandbox_id)
                if not is_current(sandbox):
                    return
                assert sandbox is not None
                if sandbox.browser_engine == BrowserEngine.CLOAKBROWSER:
                    cloak_error = await asyncio.to_thread(self.probe_cloak_health, sandbox.container_id, starting=True)
                    if cloak_error is not None:
                        async with self._acquire_sandbox_lock(sandbox_id):
                            self._apply_health_degraded_unlocked(
                                sandbox_id,
                                expected_container_id=expected_container_id,
                                expected_epoch=expected_epoch,
                                error_message=cloak_error,
                                allowed_statuses={SandboxStatus.STARTING, SandboxStatus.RUNNING},
                            )
                        return
                version = await browser_service.browser_version(sandbox)
                try:
                    window = await asyncio.to_thread(browser_service.get_viewport, sandbox)
                except Exception:
                    window = {"window_viewport": {"width": 0}}
                if (version.get("webSocketDebuggerUrl") or version.get("camoufox_ready")) and window["window_viewport"]["width"] > 0:
                    if await self._session_ready(sandbox) and await asyncio.to_thread(self._display_ready, sandbox):
                        if sandbox.browser_engine == BrowserEngine.CLOAKBROWSER:
                            diagnostic = await asyncio.to_thread(docker_adapter.cloak_control, sandbox.container_id, "status")
                            if diagnostic.get("error") or diagnostic.get("process_state") != "RUNNING":
                                await asyncio.sleep(1)
                                continue
                        async with self._acquire_sandbox_lock(sandbox_id):
                            current = registry.get(sandbox_id)
                            if not is_current(current):
                                return
                            assert current is not None
                            current.status = SandboxStatus.RUNNING
                            current.updated_at = utcnow()
                            current.last_active_at = current.updated_at
                            current.metadata.pop("runtime_error", None)
                            current.metadata.pop(self.display_error_key, None)
                            current.metadata.pop(self.session_error_key, None)
                            current.metadata.pop("xpra_error", None)
                            current.metadata.pop("display", None)
                            self._bump_epoch(sandbox_id)
                            registry.put(current)
                            return
                await asyncio.sleep(1)
            sandbox = registry.get(sandbox_id)
            if is_current(sandbox):
                assert sandbox is not None
                display_ok = await asyncio.to_thread(self._display_ready, sandbox)
                session_ok = await self._session_ready(sandbox) if display_ok else True
                async with self._acquire_sandbox_lock(sandbox_id):
                    current = registry.get(sandbox_id)
                    if not is_current(current):
                        return
                    assert current is not None
                    current.status = SandboxStatus.DEGRADED
                    current.metadata["runtime_error"] = "sandbox readiness timed out"
                    current.metadata["display"] = current.runtime.display
                    current.metadata.pop(self.display_error_key, None)
                    current.metadata.pop(self.session_error_key, None)
                    current.metadata.pop("xpra_error", None)
                    if not display_ok:
                        current.metadata[self.display_error_key] = "display unavailable"
                    elif not session_ok:
                        current.metadata[self.session_error_key] = "session service unavailable"
                    current.updated_at = utcnow()
                    self._bump_epoch(sandbox_id)
                    registry.put(current)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("sandbox readiness probe failed for %s: %s", sandbox_id, exc)
            error_detail = (
                "sandbox readiness timed out waiting for docker probe"
                if isinstance(exc, subprocess.TimeoutExpired)
                else f"sandbox readiness failed: {exc}"
            )
            async with self._acquire_sandbox_lock(sandbox_id):
                current = registry.get(sandbox_id)
                if is_current(current):
                    assert current is not None
                    current.status = SandboxStatus.DEGRADED
                    current.metadata["runtime_error"] = error_detail
                    current.updated_at = utcnow()
                    self._bump_epoch(sandbox_id)
                    registry.put(current)

    def _stop_camoufox(self, sandbox: SandboxRecord) -> None:
        if docker_adapter.camoufox_exited(sandbox.container_id):
            return
        try:
            docker_adapter.camoufox_control(sandbox.container_id, {"action": "stop"})
        except RuntimeError as exc:
            sandbox.status = SandboxStatus.DEGRADED
            sandbox.metadata["runtime_error"] = str(exc)
            self._bump_epoch(sandbox.id)
            registry.put(sandbox)
            raise HTTPException(status_code=409, detail="Camoufox stop failed; container and profile preserved") from exc

    def probe_camoufox_health(self, container_id: str | None) -> str | None:
        if not container_id:
            return None
        try:
            docker_adapter.camoufox_control(container_id, {"action": "status"})
        except RuntimeError as exc:
            return str(exc)
        return None

    def probe_fingerprint_chromium_health(self, sandbox: SandboxRecord) -> str | None:
        if not sandbox.container_id:
            return None
        url = f"http://{sandbox.runtime.host}:{sandbox.runtime.cdp_port}/json/version"
        payload: dict = {}
        try:
            response = httpx.get(url, timeout=2.0, trust_env=False)
            response.raise_for_status()
            payload = response.json()
        except Exception:
            payload = browser_service._browser_version_via_exec(sandbox)
        if isinstance(payload, dict) and payload.get("webSocketDebuggerUrl"):
            return None
        return "fingerprint-chromium CDP endpoint is unavailable; restart or pause the sandbox."

    async def probe_fingerprint_chromium_health_async(self, sandbox: SandboxRecord) -> str | None:
        if not sandbox.container_id:
            return None
        payload = await browser_service.browser_version(sandbox)
        if isinstance(payload, dict) and payload.get("webSocketDebuggerUrl"):
            return None
        return "fingerprint-chromium CDP endpoint is unavailable; restart or pause the sandbox."

    def probe_cloak_health(self, container_id: str | None, *, starting: bool = False) -> str | None:
        if not container_id:
            return None
        diagnostic = docker_adapter.cloak_control(container_id, "status")
        error = diagnostic.get("error")
        if starting and error and error.get("code") == "CONTROL_UNAVAILABLE":
            return None  # Supervisor may not have opened its socket yet.
        if not error and diagnostic.get("process_state") in ({"RUNNING", "STARTING", "STOPPED"} if starting else {"RUNNING"}):
            return None
        return (
            f"{error['code']}: {error['message']}" if error else "Cloak browser is not running; restart or pause the sandbox."
        )

    def _apply_health_degraded_unlocked(
        self,
        sandbox_id: str,
        *,
        expected_container_id: str | None,
        expected_epoch: int,
        error_message: str,
        allowed_statuses: set[SandboxStatus] | None = None,
    ) -> bool:
        current = registry.get(sandbox_id)
        valid_statuses = allowed_statuses or {SandboxStatus.RUNNING}
        if (
            current is None
            or current.container_id != expected_container_id
            or self._state_epoch.get(sandbox_id, 0) != expected_epoch
            or current.status not in valid_statuses
        ):
            return False
        current.status = SandboxStatus.DEGRADED
        current.updated_at = utcnow()
        current.metadata["runtime_error"] = error_message
        self._bump_epoch(sandbox_id)
        registry.put(current)
        return True

    async def apply_health_degraded(
        self,
        sandbox_id: str,
        *,
        expected_container_id: str | None,
        expected_epoch: int,
        error_message: str,
        allowed_statuses: set[SandboxStatus] | None = None,
    ) -> bool:
        async with self._acquire_sandbox_lock(sandbox_id):
            return self._apply_health_degraded_unlocked(
                sandbox_id,
                expected_container_id=expected_container_id,
                expected_epoch=expected_epoch,
                error_message=error_message,
                allowed_statuses=allowed_statuses,
            )

    def check_camoufox_health(self, sandbox: SandboxRecord) -> None:
        expected_container_id = sandbox.container_id
        expected_epoch = self.current_epoch(sandbox.id)
        error = self.probe_camoufox_health(expected_container_id)
        if error is not None:
            self._apply_health_degraded_unlocked(
                sandbox.id,
                expected_container_id=expected_container_id,
                expected_epoch=expected_epoch,
                error_message=error,
                allowed_statuses={SandboxStatus.RUNNING},
            )

    async def check_camoufox_health_async(self, sandbox: SandboxRecord) -> bool:
        current = registry.get(sandbox.id)
        if current is None or current.status != SandboxStatus.RUNNING or not current.container_id:
            return False
        expected_container_id = current.container_id
        expected_epoch = self.current_epoch(current.id)
        error = await asyncio.to_thread(self.probe_camoufox_health, expected_container_id)
        if error is None:
            return False
        return await self.apply_health_degraded(
            current.id,
            expected_container_id=expected_container_id,
            expected_epoch=expected_epoch,
            error_message=error,
            allowed_statuses={SandboxStatus.RUNNING},
        )

    def _stop_cloak(self, sandbox: SandboxRecord) -> None:
        result = docker_adapter.cloak_control(sandbox.container_id, "stop")
        if not result.get("stopped"):
            sandbox.status = SandboxStatus.DEGRADED
            sandbox.metadata["runtime_error"] = "Cloak could not be stopped; container and profile preserved."
            self._bump_epoch(sandbox.id)
            registry.put(sandbox)
            raise HTTPException(status_code=409, detail=sandbox.metadata["runtime_error"])

    def _remove_runtime(self, sandbox: SandboxRecord) -> None:
        if not sandbox.container_id:
            return
        if sandbox.browser_engine == BrowserEngine.CAMOUFOX:
            if docker_adapter.container_exists(sandbox.container_id):
                self._stop_camoufox(sandbox)
            if not docker_adapter.remove_container(sandbox.container_id):
                raise HTTPException(status_code=409, detail="Container removal failed; profile preserved")
        elif sandbox.browser_engine == BrowserEngine.CLOAKBROWSER:
            if docker_adapter.container_exists(sandbox.container_id):
                self._stop_cloak(sandbox)
            if not docker_adapter.remove_container(sandbox.container_id):
                raise HTTPException(status_code=409, detail="Container removal failed; profile preserved. Inspect Docker and retry.")
        else:
            docker_adapter.remove_container(sandbox.container_id)

    def check_cloak_health(self, sandbox: SandboxRecord, *, starting: bool = False) -> bool:
        expected_container_id = sandbox.container_id
        expected_epoch = self.current_epoch(sandbox.id)
        error = self.probe_cloak_health(expected_container_id, starting=starting)
        if error is None:
            return False
        allowed = {SandboxStatus.STARTING, SandboxStatus.RUNNING} if starting else {SandboxStatus.RUNNING}
        self._apply_health_degraded_unlocked(
            sandbox.id,
            expected_container_id=expected_container_id,
            expected_epoch=expected_epoch,
            error_message=error,
            allowed_statuses=allowed,
        )
        return True

    async def check_cloak_health_async(self, sandbox: SandboxRecord, *, starting: bool = False) -> bool:
        allowed = {SandboxStatus.STARTING, SandboxStatus.RUNNING} if starting else {SandboxStatus.RUNNING}
        current = registry.get(sandbox.id)
        if current is None or current.status not in allowed or not current.container_id:
            return False
        expected_container_id = current.container_id
        expected_epoch = self.current_epoch(current.id)
        error = await asyncio.to_thread(self.probe_cloak_health, expected_container_id, starting=starting)
        if error is None:
            return False
        return await self.apply_health_degraded(
            current.id,
            expected_container_id=expected_container_id,
            expected_epoch=expected_epoch,
            error_message=error,
            allowed_statuses=allowed,
        )

    def _schedule_readiness_probe(self, sandbox_id: str, *, timeout_sec: int) -> None:
        existing = self._readiness_tasks.get(sandbox_id)
        if existing is not None and not existing.done():
            return

        async def runner() -> None:
            try:
                await self._wait_until_ready(sandbox_id, timeout_sec=timeout_sec)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("background sandbox readiness failed for %s", sandbox_id)
                async with self._acquire_sandbox_lock(sandbox_id):
                    sandbox = registry.get(sandbox_id)
                    if sandbox is not None and sandbox.status == SandboxStatus.STARTING:
                        sandbox.status = SandboxStatus.DEGRADED
                        sandbox.updated_at = utcnow()
                        sandbox.metadata["runtime_error"] = "Sandbox background readiness failed; inspect API logs. Container and profile preserved."
                        self._bump_epoch(sandbox_id)
                        registry.put(sandbox)

        task = asyncio.create_task(runner())
        self._readiness_tasks[sandbox_id] = task

        def cleanup(done_task: asyncio.Task[None]) -> None:
            current = self._readiness_tasks.get(sandbox_id)
            if current is done_task:
                self._readiness_tasks.pop(sandbox_id, None)

        task.add_done_callback(cleanup)

    def _cancel_readiness_task(self, sandbox_id: str) -> None:
        task = self._readiness_tasks.pop(sandbox_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _display_ready(self, sandbox: SandboxRecord) -> bool:
        if not sandbox.container_id:
            return False
        script = (
            f'export DISPLAY="{sandbox.runtime.display}"; xdpyinfo -display "{sandbox.runtime.display}" >/dev/null 2>&1 && xpra info --display="{sandbox.runtime.display}" >/dev/null 2>&1'
            if sandbox.kind == SandboxKind.XPRA
            else f'export DISPLAY="{sandbox.runtime.display}"; xdpyinfo -display "{sandbox.runtime.display}" >/dev/null 2>&1'
        )
        try:
            proc = docker_adapter.exec_shell(sandbox.container_id, script)
        except (subprocess.TimeoutExpired, OSError):
            logger.warning("display readiness probe timed out or failed for sandbox %s", sandbox.id)
            return False
        return proc.returncode == 0

    async def _session_ready(self, sandbox: SandboxRecord) -> bool:
        path = "/" if sandbox.kind == SandboxKind.XPRA else "/vnc.html"
        try:
            async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
                response = await client.get(f"http://{sandbox.runtime.host}:{sandbox.runtime.session_port}{path}")
                return response.status_code < 500
        except Exception:
            return False

    def _normalize_alias(self, alias: str | None, *, sandbox_id: str | None) -> str | None:
        if alias is None:
            return None
        value = alias.strip()
        if not value:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="alias must not be empty")
        if not ALIAS_PATTERN.fullmatch(value):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="alias must match ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}$")
        if value in self._reserved_aliases:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="alias already exists")
        existing_id = registry.get(value)
        if existing_id is not None and existing_id.id != sandbox_id:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="alias already exists")
        existing = registry.get_by_alias(value)
        if existing is not None and existing.id != sandbox_id:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="alias already exists")
        return value


lifecycle_service = SandboxLifecycleService()
