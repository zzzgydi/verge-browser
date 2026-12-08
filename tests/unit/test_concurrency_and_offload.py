from __future__ import annotations

import asyncio
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.main import _check_container_health_async
from app.models.sandbox import BrowserEngine, RuntimeEndpoint, SandboxKind, SandboxRecord, SandboxStatus
from app.routes import sandboxes as sandboxes_route
from app.schemas.sandbox import CreateSandboxRequest, UpdateSandboxRequest
from app.services.docker_adapter import ContainerCreateResult, docker_adapter
from app.services.lifecycle import SandboxLifecycleService, lifecycle_service
from app.services.registry import registry


def _make_sandbox(
    tmp_path: Path,
    sandbox_id: str,
    *,
    alias: str | None = None,
    status: SandboxStatus = SandboxStatus.RUNNING,
    created_at: datetime | None = None,
    container_id: str | None = "cid-1",
) -> SandboxRecord:
    root = tmp_path / sandbox_id
    workspace = root / "workspace"
    now = created_at or datetime.now(timezone.utc)
    return SandboxRecord(
        id=sandbox_id,
        alias=alias,
        kind=SandboxKind.XVFB_VNC,
        status=status,
        created_at=now,
        updated_at=now,
        last_active_at=now,
        workspace_dir=workspace,
        downloads_dir=workspace / "downloads",
        uploads_dir=workspace / "uploads",
        browser_profile_dir=workspace / "browser-profile",
        container_id=container_id,
        runtime=RuntimeEndpoint(host="127.0.0.1", cdp_port=9223, session_port=6080, display=":99"),
    )


def _dummy_request() -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/sandbox",
            "raw_path": b"/sandbox",
            "query_string": b"",
            "headers": [],
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 12345),
        }
    )


@pytest.fixture(autouse=True)
def clean_registry():
    existing = list(registry.all())
    for item in existing:
        registry.remove(item.id)
    yield
    for item in list(registry.all()):
        registry.remove(item.id)


@pytest.mark.asyncio
async def test_blocking_viewport_probe_does_not_block_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = _make_sandbox(tmp_path, "sb_slow")
    registry.put(sandbox)

    async def fake_version(_sandbox):
        return {"Browser": "Chromium/120"}

    def slow_viewport(_sandbox):
        time.sleep(0.25)
        return {
            "window_viewport": {"x": 0, "y": 0, "width": 1280, "height": 720},
            "page_viewport": {"x": 0, "y": 80, "width": 1280, "height": 640},
            "active_window": {"window_id": "1", "x": 0, "y": 0, "title": "Chromium"},
        }

    monkeypatch.setattr("app.routes.sandboxes.browser_service.browser_version", fake_version)
    monkeypatch.setattr("app.routes.sandboxes.browser_service.get_viewport", slow_viewport)

    fast_ticks = 0

    async def heartbeat() -> None:
        nonlocal fast_ticks
        for _ in range(5):
            await asyncio.sleep(0.02)
            fast_ticks += 1

    start = time.monotonic()
    list_task = asyncio.create_task(sandboxes_route.list_sandboxes(_dummy_request(), subject="admin"))
    hb_task = asyncio.create_task(heartbeat())
    await hb_task
    hb_elapsed = time.monotonic() - start
    envelope = await list_task

    assert fast_ticks == 5
    # Heartbeat (5 * 20ms = ~100ms) must finish well before the 250ms blocking probe if offloaded.
    assert hb_elapsed < 0.22
    assert len(envelope.data) == 1
    assert envelope.data[0].browser.window_viewport is not None


@pytest.mark.asyncio
async def test_list_sandboxes_preserves_order_and_isolates_probe_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    sb_old = _make_sandbox(tmp_path, "sb_old", created_at=t0, container_id="cid-old")
    sb_bad = _make_sandbox(tmp_path, "sb_bad", created_at=t0 + timedelta(seconds=10), container_id="cid-bad")
    sb_new = _make_sandbox(tmp_path, "sb_new", created_at=t0 + timedelta(seconds=20), container_id="cid-new")
    for sb in (sb_old, sb_bad, sb_new):
        registry.put(sb)

    async def fake_enrich(request: Request, sandbox: SandboxRecord, subject: str):
        if sandbox.id == "sb_bad":
            raise RuntimeError("boom during probe")
        return sandboxes_route._to_response(request, sandbox, subject)

    monkeypatch.setattr("app.routes.sandboxes._enrich_response", fake_enrich)

    envelope = await sandboxes_route.list_sandboxes(_dummy_request(), subject="admin")
    assert [item.id for item in envelope.data] == ["sb_new", "sb_bad", "sb_old"]


@pytest.mark.asyncio
async def test_same_sandbox_lifecycle_ops_serialize_and_stale_readiness_does_not_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = SandboxLifecycleService()
    sandbox = _make_sandbox(tmp_path, "sb_mutex", alias="mutex-alias", status=SandboxStatus.RUNNING, container_id="cid-1")
    registry.put(sandbox)

    events: list[str] = []
    restart_entered = asyncio.Event()
    release_restart = asyncio.Event()

    async def slow_wait(sandbox_id: str, *, timeout_sec: int) -> None:
        del sandbox_id, timeout_sec
        events.append("restart_wait_start")
        restart_entered.set()
        await release_restart.wait()
        events.append("restart_wait_end")

    monkeypatch.setattr("app.services.lifecycle.docker_adapter.container_exists", lambda cid: cid == "cid-1")
    monkeypatch.setattr("app.services.lifecycle.docker_adapter.restart_browser", lambda cid: True)
    monkeypatch.setattr("app.services.lifecycle.docker_adapter.remove_container", lambda cid: True)
    monkeypatch.setattr(service, "_wait_until_ready", slow_wait)

    restart_task = asyncio.create_task(service.restart_browser("sb_mutex"))
    await restart_entered.wait()

    # Call pause via alias while restart is holding the canonical lock.
    pause_task = asyncio.create_task(service.pause_async("mutex-alias"))
    await asyncio.sleep(0.03)
    assert not pause_task.done()

    release_restart.set()
    await restart_task
    assert await pause_task is True
    events.append("pause_done")

    assert events == ["restart_wait_start", "restart_wait_end", "pause_done"]
    final = registry.get("sb_mutex")
    assert final is not None
    assert final.status == SandboxStatus.STOPPED


@pytest.mark.asyncio
async def test_stale_background_readiness_cannot_overwrite_paused_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = SandboxLifecycleService()
    sandbox = _make_sandbox(tmp_path, "sb_stale", status=SandboxStatus.STARTING, container_id="cid-old")
    registry.put(sandbox)

    probe_started = asyncio.Event()
    allow_probe_finish = asyncio.Event()

    async def slow_browser_version(_sandbox):
        probe_started.set()
        await allow_probe_finish.wait()
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/browser/1"}

    monkeypatch.setattr("app.services.lifecycle.browser_service.browser_version", slow_browser_version)
    monkeypatch.setattr(
        "app.services.lifecycle.browser_service.get_viewport",
        lambda _sb: {"window_viewport": {"width": 1280}},
    )
    monkeypatch.setattr(service, "_display_ready", lambda _sb: True)

    async def fake_session_ready(_sb):
        return True

    monkeypatch.setattr(service, "_session_ready", fake_session_ready)
    monkeypatch.setattr("app.services.lifecycle.docker_adapter.remove_container", lambda _cid: True)

    readiness_task = asyncio.create_task(service._wait_until_ready("sb_stale", timeout_sec=5))
    await probe_started.wait()

    # Pause while readiness probe is mid-flight.
    assert await service.pause_async("sb_stale") is True
    allow_probe_finish.set()
    await readiness_task

    current = registry.get("sb_stale")
    assert current is not None
    assert current.status == SandboxStatus.STOPPED
    assert current.container_id is None


@pytest.mark.asyncio
async def test_different_sandboxes_run_lifecycle_ops_in_parallel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = SandboxLifecycleService()
    sb1 = _make_sandbox(tmp_path, "sb_par_1", status=SandboxStatus.STOPPED, container_id=None)
    sb2 = _make_sandbox(tmp_path, "sb_par_2", status=SandboxStatus.STOPPED, container_id=None)
    registry.put(sb1)
    registry.put(sb2)

    active = 0
    max_active = 0

    def slow_create_container(**kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        time.sleep(0.15)
        active -= 1
        return ContainerCreateResult(container_id=f"cid-{kwargs['sandbox_id']}", host="127.0.0.1")

    async def instant_ready(sandbox_id: str, *, timeout_sec: int) -> None:
        del timeout_sec
        current = registry.get(sandbox_id)
        if current is not None:
            current.status = SandboxStatus.RUNNING
            registry.put(current)

    monkeypatch.setattr("app.services.lifecycle.docker_adapter.is_available", lambda: True)
    monkeypatch.setattr("app.services.lifecycle.docker_adapter.image_exists", lambda _img: True)
    monkeypatch.setattr("app.services.lifecycle.docker_adapter.create_container", slow_create_container)
    monkeypatch.setattr(service, "_wait_until_ready", instant_ready)

    res1, res2 = await asyncio.gather(service.resume("sb_par_1"), service.resume("sb_par_2"))
    assert res1 is True and res2 is True
    assert max_active == 2


@pytest.mark.asyncio
async def test_health_probe_race_does_not_resurrect_deleted_or_overwrite_paused_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sb_del = _make_sandbox(tmp_path, "sb_health_del", status=SandboxStatus.RUNNING, container_id="cid-del")
    sb_pause = _make_sandbox(tmp_path, "sb_health_pause", status=SandboxStatus.RUNNING, container_id="cid-pause")
    registry.put(sb_del)
    registry.put(sb_pause)

    probe_entered = threading.Event()
    release_probe = threading.Event()
    entered_count = 0

    def slow_container_exists(cid: str) -> bool:
        nonlocal entered_count
        if cid in {"cid-del", "cid-pause"}:
            entered_count += 1
            if entered_count == 1:
                probe_entered.set()
            release_probe.wait(timeout=2.0)
            return False
        return True

    monkeypatch.setattr("app.main.docker_adapter.container_exists", slow_container_exists)
    monkeypatch.setattr("app.services.lifecycle.docker_adapter.remove_container", lambda _cid: True)

    health_task = asyncio.create_task(_check_container_health_async())
    await asyncio.to_thread(probe_entered.wait, 2.0)

    # Delete one sandbox and pause the other while the health check is mid-flight.
    assert await lifecycle_service.destroy_async("sb_health_del") is True
    assert await lifecycle_service.pause_async("sb_health_pause") is True

    release_probe.set()
    await health_task

    # Deleted sandbox must not be resurrected; paused sandbox must remain STOPPED.
    assert registry.get("sb_health_del") is None
    paused = registry.get("sb_health_pause")
    assert paused is not None
    assert paused.status == SandboxStatus.STOPPED
    assert paused.container_id is None


@pytest.mark.asyncio
async def test_chromium_readiness_race_does_not_resurrect_deleted_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = SandboxLifecycleService()
    sandbox = _make_sandbox(tmp_path, "sb_ready_del", status=SandboxStatus.STARTING, container_id="cid-ready")
    registry.put(sandbox)

    probe_started = asyncio.Event()
    allow_finish = asyncio.Event()

    async def slow_version(_sb):
        probe_started.set()
        await allow_finish.wait()
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/browser/1"}

    monkeypatch.setattr("app.services.lifecycle.browser_service.browser_version", slow_version)
    monkeypatch.setattr(
        "app.services.lifecycle.browser_service.get_viewport",
        lambda _sb: {"window_viewport": {"width": 1280}},
    )
    monkeypatch.setattr(service, "_display_ready", lambda _sb: True)

    async def fake_session_ready(_sb):
        return True

    monkeypatch.setattr(service, "_session_ready", fake_session_ready)
    monkeypatch.setattr("app.services.lifecycle.docker_adapter.remove_container", lambda _cid: True)

    ready_task = asyncio.create_task(service._wait_until_ready("sb_ready_del", timeout_sec=5))
    await probe_started.wait()

    assert await service.destroy_async("sb_ready_del") is True
    allow_finish.set()
    await ready_task

    assert registry.get("sb_ready_del") is None


@pytest.mark.asyncio
async def test_concurrent_create_same_alias_allows_only_one_and_releases_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = SandboxLifecycleService()
    monkeypatch.setenv("VERGE_SANDBOX_BASE_DIR", str(tmp_path))
    from app.config import get_settings

    get_settings.cache_clear()
    try:
        entered = threading.Event()
        release = threading.Event()

        def slow_create_container(**kwargs):
            entered.set()
            release.wait(timeout=2.0)
            return ContainerCreateResult(container_id=f"cid-{kwargs['sandbox_id']}", host="127.0.0.1")

        async def instant_ready(sandbox_id: str, *, timeout_sec: int) -> None:
            del timeout_sec
            current = registry.get(sandbox_id)
            if current is not None:
                current.status = SandboxStatus.RUNNING
                registry.put(current)

        monkeypatch.setattr("app.services.lifecycle.docker_adapter.is_available", lambda: True)
        monkeypatch.setattr("app.services.lifecycle.docker_adapter.image_exists", lambda _img: True)
        monkeypatch.setattr("app.services.lifecycle.docker_adapter.create_container", slow_create_container)
        monkeypatch.setattr(service, "_wait_until_ready", instant_ready)

        req = CreateSandboxRequest(alias="unique-alias")
        first_task = asyncio.create_task(service.create(req))
        await asyncio.to_thread(entered.wait, 2.0)

        with pytest.raises(HTTPException) as exc:
            await service.create(req)
        assert exc.value.status_code == 409
        assert "alias already exists" in exc.value.detail

        release.set()
        created = await first_task
        assert created.alias == "unique-alias"
        assert len([sb for sb in registry.all() if sb.alias == "unique-alias"]) == 1

        # If create fails before registering, the alias reservation must be released.
        def failing_create_container(**_kwargs):
            raise RuntimeError("docker exploded")

        monkeypatch.setattr("app.services.lifecycle.docker_adapter.create_container", failing_create_container)
        with pytest.raises(RuntimeError, match="docker exploded"):
            await service.create(CreateSandboxRequest(alias="retry-alias"))

        monkeypatch.setattr(
            "app.services.lifecycle.docker_adapter.create_container",
            lambda **kwargs: ContainerCreateResult(container_id=f"cid-{kwargs['sandbox_id']}", host="127.0.0.1"),
        )
        recovered = await service.create(CreateSandboxRequest(alias="retry-alias"))
        assert recovered.alias == "retry-alias"
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_foreground_readiness_finalizes_degraded_on_docker_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = SandboxLifecycleService()
    sb_exec_timeout = _make_sandbox(tmp_path, "sb_timeout_1", status=SandboxStatus.STARTING, container_id="cid-t1")
    registry.put(sb_exec_timeout)

    async def ready_version(_sb):
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/browser/1"}

    async def ready_session(_sb):
        return True

    def timeout_exec_shell(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["docker", "exec"], timeout=30)

    monkeypatch.setattr("app.services.lifecycle.browser_service.browser_version", ready_version)
    monkeypatch.setattr(
        "app.services.lifecycle.browser_service.get_viewport",
        lambda _sb: {"window_viewport": {"width": 1280}},
    )
    monkeypatch.setattr(service, "_session_ready", ready_session)
    monkeypatch.setattr("app.services.lifecycle.docker_adapter.exec_shell", timeout_exec_shell)

    await service._wait_until_ready("sb_timeout_1", timeout_sec=0)
    final_1 = registry.get("sb_timeout_1")
    assert final_1 is not None
    assert final_1.status == SandboxStatus.DEGRADED
    assert "timed out" in final_1.metadata.get("runtime_error", "")

    # Also ensure an unexpected TimeoutExpired directly from a probe still finalizes to DEGRADED.
    sb_probe_timeout = _make_sandbox(tmp_path, "sb_timeout_2", status=SandboxStatus.STARTING, container_id="cid-t2")
    registry.put(sb_probe_timeout)

    async def exploding_version(_sb):
        raise subprocess.TimeoutExpired(cmd=["docker", "exec"], timeout=30)

    monkeypatch.setattr("app.services.lifecycle.browser_service.browser_version", exploding_version)

    await service._wait_until_ready("sb_timeout_2", timeout_sec=1)
    final_2 = registry.get("sb_timeout_2")
    assert final_2 is not None
    assert final_2.status == SandboxStatus.DEGRADED
    assert "timed out" in final_2.metadata.get("runtime_error", "")


@pytest.mark.asyncio
async def test_health_probe_started_during_restart_precheck_cannot_overwrite_restart_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _make_sandbox(tmp_path, "sb_restart_race", status=SandboxStatus.RUNNING, container_id="cid-camo")
    sandbox.browser_engine = BrowserEngine.CAMOUFOX
    registry.put(sandbox)

    precheck_entered = threading.Event()
    release_precheck = threading.Event()
    probe_entered = threading.Event()
    release_probe = threading.Event()

    def slow_camoufox_precheck(*_args, **_kwargs):
        precheck_entered.set()
        release_precheck.wait(timeout=2.0)
        return None

    def slow_probe_camoufox(_cid: str | None) -> str | None:
        probe_entered.set()
        release_probe.wait(timeout=2.0)
        return "camoufox stopped during restart"

    async def ready_version(_sb):
        return {"camoufox_ready": True}

    async def ready_session(_sb):
        return True

    monkeypatch.setattr("app.services.lifecycle.camoufox_unavailable_reason", slow_camoufox_precheck)
    monkeypatch.setattr(lifecycle_service, "probe_camoufox_health", slow_probe_camoufox)
    monkeypatch.setattr("app.services.lifecycle.docker_adapter.container_exists", lambda cid: cid == "cid-camo")
    monkeypatch.setattr("app.services.lifecycle.docker_adapter.camoufox_exited", lambda _cid: True)
    monkeypatch.setattr("app.services.lifecycle.docker_adapter.restart_camoufox", lambda _cid: True)
    monkeypatch.setattr("app.services.lifecycle.browser_service.browser_version", ready_version)
    monkeypatch.setattr(
        "app.services.lifecycle.browser_service.get_viewport",
        lambda _sb: {"window_viewport": {"width": 1280}},
    )
    monkeypatch.setattr(lifecycle_service, "_display_ready", lambda _sb: True)
    monkeypatch.setattr(lifecycle_service, "_session_ready", ready_session)

    restart_task = asyncio.create_task(lifecycle_service.restart_browser("sb_restart_race"))
    assert await asyncio.to_thread(precheck_entered.wait, 2.0)

    # While restart is still in precheck (status is still RUNNING and start epoch was already bumped),
    # a health probe starts and captures the precheck epoch.
    health_task = asyncio.create_task(lifecycle_service.check_camoufox_health_async(sandbox))
    assert await asyncio.to_thread(probe_entered.wait, 2.0)

    # Let restart complete and transition STARTING -> RUNNING.
    release_precheck.set()
    assert await restart_task is True

    # Now let the stale precheck-era health probe finish with an error.
    release_probe.set()
    assert await health_task is False

    final = registry.get("sb_restart_race")
    assert final is not None
    assert final.status == SandboxStatus.RUNNING
    assert "runtime_error" not in final.metadata

    # Background health check must also skip STARTING sandboxes so it never degrades an in-flight restart.
    starting_sb = _make_sandbox(tmp_path, "sb_starting_skip", status=SandboxStatus.STARTING, container_id="cid-starting")
    registry.put(starting_sb)
    monkeypatch.setattr("app.main.docker_adapter.container_exists", lambda _cid: False)
    await _check_container_health_async()
    still_starting = registry.get("sb_starting_skip")
    assert still_starting is not None
    assert still_starting.status == SandboxStatus.STARTING


@pytest.mark.asyncio
async def test_patch_and_delete_concurrent_cannot_resurrect_deleted_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _make_sandbox(tmp_path, "sb_patch_del", alias="patch-del-alias", status=SandboxStatus.RUNNING, container_id="cid-pd")
    registry.put(sandbox)

    remove_entered = threading.Event()
    release_remove = threading.Event()

    def slow_remove_container(_cid: str) -> bool:
        remove_entered.set()
        release_remove.wait(timeout=2.0)
        return True

    monkeypatch.setattr("app.services.lifecycle.docker_adapter.remove_container", slow_remove_container)

    delete_task = asyncio.create_task(lifecycle_service.destroy_async("sb_patch_del"))
    assert await asyncio.to_thread(remove_entered.wait, 2.0)

    patch_task = asyncio.create_task(
        sandboxes_route.update_sandbox(
            _dummy_request(),
            "patch-del-alias",
            UpdateSandboxRequest(metadata={"resurrect": "no"}),
            subject="admin",
        )
    )
    await asyncio.sleep(0.03)
    assert not patch_task.done()

    release_remove.set()
    assert await delete_task is True

    with pytest.raises(HTTPException) as exc:
        await patch_task
    assert exc.value.status_code == 404
    assert registry.get("sb_patch_del") is None
    assert registry.get_by_alias("patch-del-alias") is None


@pytest.mark.asyncio
async def test_camoufox_restart_timeout_transitions_to_degraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = SandboxLifecycleService()

    # Case 1: docker_adapter.exec times out inside docker_adapter.restart_camoufox.
    sb1 = _make_sandbox(tmp_path, "sb_camo_to_1", status=SandboxStatus.RUNNING, container_id="cid-camo-1")
    sb1.browser_engine = BrowserEngine.CAMOUFOX
    registry.put(sb1)

    monkeypatch.setattr("app.services.lifecycle.camoufox_unavailable_reason", lambda **_kw: None)
    monkeypatch.setattr("app.services.lifecycle.docker_adapter.container_exists", lambda _cid: True)
    monkeypatch.setattr("app.services.lifecycle.docker_adapter.camoufox_exited", lambda _cid: True)

    def timeout_exec(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["docker", "exec"], timeout=30)

    monkeypatch.setattr(docker_adapter, "exec", timeout_exec)

    assert await service.restart_browser("sb_camo_to_1") is False
    final_1 = registry.get("sb_camo_to_1")
    assert final_1 is not None
    assert final_1.status == SandboxStatus.DEGRADED
    assert final_1.metadata.get("runtime_error")

    # Case 2: restart_camoufox itself raises TimeoutExpired directly.
    sb2 = _make_sandbox(tmp_path, "sb_camo_to_2", status=SandboxStatus.RUNNING, container_id="cid-camo-2")
    sb2.browser_engine = BrowserEngine.CAMOUFOX
    registry.put(sb2)

    def timeout_restart(_cid: str) -> bool:
        raise subprocess.TimeoutExpired(cmd=["docker", "exec"], timeout=30)

    monkeypatch.setattr("app.services.lifecycle.docker_adapter.restart_camoufox", timeout_restart)

    assert await service.restart_browser("sb_camo_to_2") is False
    final_2 = registry.get("sb_camo_to_2")
    assert final_2 is not None
    assert final_2.status == SandboxStatus.DEGRADED
    assert "timed out" in final_2.metadata.get("runtime_error", "")

