from __future__ import annotations

import base64
import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest
import websockets
from fastapi import HTTPException

from app.models.sandbox import BrowserEngine, RuntimeEndpoint, SandboxKind, SandboxRecord, SandboxStatus
from app.schemas.browser import BrowserAction, BrowserActionType, BrowserActionsRequest, ScreenshotType
from app.services.browser import BrowserService, CDP_MAX_MESSAGE_SIZE, CdpClient

MAGIC_BYTES = {
    "png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 32,
    "jpeg": b"\xff\xd8\xff\xe0" + b"\x00" * 32,
    "webp": b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 24,
}


def _sandbox(*, kind: SandboxKind = SandboxKind.XVFB_VNC, engine: BrowserEngine = BrowserEngine.CHROMIUM) -> SandboxRecord:
    root = Path("test-artifacts") / "verge-browser"
    return SandboxRecord(
        id="sb_shot",
        kind=kind,
        browser_engine=engine,
        status=SandboxStatus.RUNNING,
        workspace_dir=root / "workspace",
        downloads_dir=root / "workspace" / "downloads",
        uploads_dir=root / "workspace" / "uploads",
        browser_profile_dir=root / "workspace" / "browser-profile",
        container_id="cid-shot",
        runtime=RuntimeEndpoint(host="127.0.0.1", cdp_port=9223, display=":100"),
        metadata={},
    )


def _assert_magic(fmt: str, raw: bytes) -> None:
    if fmt == "png":
        assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    elif fmt == "jpeg":
        assert raw.startswith(b"\xff\xd8\xff")
    elif fmt == "webp":
        assert raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [SandboxKind.XVFB_VNC, SandboxKind.XPRA])
@pytest.mark.parametrize("fmt", ["png", "jpeg", "webp"])
async def test_window_screenshot_matches_requested_format_and_magic(
    kind: SandboxKind, fmt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = BrowserService()
    sandbox = _sandbox(kind=kind)
    monkeypatch.setattr(
        service,
        "_discover_window",
        lambda _: {"window_id": "101", "width": 800, "height": 600, "x": 0, "y": 0, "title": "Chromium"},
    )
    commands: list[str] = []

    def fake_exec(container_id: str, command: str, *, text: bool = True, **kwargs):
        assert container_id == "cid-shot" and text is False
        commands.append(command)
        return CompletedProcess([], 0, stdout=MAGIC_BYTES[fmt], stderr=b"")

    monkeypatch.setattr("app.services.browser.docker_adapter.exec_shell", fake_exec)
    quality = 80 if fmt in {"jpeg", "webp"} else None
    result = await service.screenshot(sandbox, ScreenshotType.window, fmt, quality=quality)

    assert result.format == fmt
    assert result.media_type == f"image/{fmt}"
    raw = base64.b64decode(result.data_base64)
    _assert_magic(fmt, raw)
    assert f"{fmt}:-" in commands[0]
    if quality is not None:
        assert f"-quality {quality}" in commands[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["png", "jpeg", "webp"])
async def test_page_screenshot_passes_exact_format_to_cdp(fmt: str, monkeypatch: pytest.MonkeyPatch) -> None:
    service = BrowserService()
    sandbox = _sandbox()
    monkeypatch.setattr(
        service,
        "get_viewport",
        lambda _: {
            "window_viewport": {"x": 0, "y": 0, "width": 800, "height": 600},
            "page_viewport": {"x": 0, "y": 80, "width": 800, "height": 520},
            "active_window": {"window_id": "101", "x": 0, "y": 0, "title": "Chromium"},
        },
    )

    async def fake_version(_sb):
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/browser/1"}

    monkeypatch.setattr(service, "upstream_browser_version", fake_version)
    captured_calls: list[tuple[str, dict]] = []

    class FakeCdp:
        def __init__(self, ws_url: str, **kwargs) -> None:
            del ws_url, kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def call(self, method: str, params=None, *, session_id=None):
            del session_id
            captured_calls.append((method, params or {}))
            if method == "Target.getTargets":
                return {"targetInfos": [{"targetId": "t1", "type": "page", "url": "https://example.com"}]}
            if method == "Target.attachToTarget":
                return {"sessionId": "s1"}
            if method == "Page.captureScreenshot":
                return {"data": base64.b64encode(MAGIC_BYTES[fmt]).decode()}
            return {}

    monkeypatch.setattr("app.services.browser.CdpClient", FakeCdp)

    quality = 75 if fmt in {"jpeg", "webp"} else None
    result = await service.screenshot(sandbox, ScreenshotType.page, fmt, quality=quality)
    assert result.format == fmt
    assert result.media_type == f"image/{fmt}"
    _assert_magic(fmt, base64.b64decode(result.data_base64))

    capture_params = dict(captured_calls)["Page.captureScreenshot"]
    assert capture_params["format"] == fmt
    if quality is not None:
        assert capture_params["quality"] == quality
    else:
        assert "quality" not in capture_params


@pytest.mark.asyncio
async def test_unsupported_screenshot_format_and_camoufox_non_png_return_422() -> None:
    service = BrowserService()
    chromium = _sandbox(engine=BrowserEngine.CHROMIUM)
    with pytest.raises(HTTPException) as err:
        await service.screenshot(chromium, ScreenshotType.window, "bmp")
    assert err.value.status_code == 422

    camoufox = _sandbox(engine=BrowserEngine.CAMOUFOX)
    with pytest.raises(HTTPException) as err2:
        await service.screenshot(camoufox, ScreenshotType.page, "jpeg")
    assert err2.value.status_code == 422


@pytest.mark.asyncio
async def test_cdp_client_supports_frames_over_1mib_and_enforces_upper_bound() -> None:
    # 1.5 MiB payload (> websockets default 1 MiB, < 16 MiB bound)
    large_payload = "A" * (1536 * 1024)

    async def handler(ws) -> None:
        raw = await ws.recv()
        req = json.loads(raw)
        await ws.send(json.dumps({"id": req["id"], "result": {"data": large_payload}}))

    async with websockets.serve(handler, "127.0.0.1", 0, max_size=CDP_MAX_MESSAGE_SIZE) as server:
        port = server.sockets[0].getsockname()[1]
        ws_url = f"ws://127.0.0.1:{port}"

        async with CdpClient(ws_url) as cdp:
            assert cdp.max_size == CDP_MAX_MESSAGE_SIZE
            result = await cdp.call("Page.captureScreenshot")
            assert len(result["data"]) == len(large_payload)

        # Exceeding a smaller configured bound fails cleanly instead of accepting unbounded frames.
        with pytest.raises(websockets.exceptions.ConnectionClosedError):
            async with CdpClient(ws_url, max_size=64 * 1024) as small_cdp:
                await small_cdp.call("Page.captureScreenshot")


@pytest.mark.asyncio
async def test_execute_actions_screenshot_after_success_and_non_destructive_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = BrowserService()
    sandbox = _sandbox()
    monkeypatch.setattr(
        service,
        "get_viewport",
        lambda _: {
            "window_viewport": {"x": 0, "y": 0, "width": 800, "height": 600},
            "page_viewport": {"x": 0, "y": 80, "width": 800, "height": 520},
            "active_window": {"window_id": "101", "x": 0, "y": 0, "title": "Chromium"},
        },
    )
    monkeypatch.setattr(service, "_window_screenshot", lambda *args, **kwargs: MAGIC_BYTES["png"])

    req_no_shot = BrowserActionsRequest(
        actions=[BrowserAction(type=BrowserActionType.WAIT, duration_ms=0)],
        screenshot_after=False,
    )
    res_no_shot = await service.execute_actions(sandbox, req_no_shot)
    assert res_no_shot.ok is True
    assert res_no_shot.executed == 1
    assert res_no_shot.screenshot_after is False
    assert res_no_shot.screenshot is None

    req_with_shot = BrowserActionsRequest(
        actions=[BrowserAction(type=BrowserActionType.WAIT, duration_ms=0)],
        screenshot_after=True,
    )
    res_with_shot = await service.execute_actions(sandbox, req_with_shot)
    assert res_with_shot.ok is True
    assert res_with_shot.executed == 1
    assert res_with_shot.screenshot_after is True
    assert res_with_shot.screenshot is not None
    assert res_with_shot.screenshot.format == "png"
    assert res_with_shot.screenshot.media_type == "image/png"

    # Now simulate screenshot capture failing AFTER the action already executed.
    def failing_shot(*args, **kwargs):
        raise HTTPException(status_code=502, detail="window screenshot failed")

    monkeypatch.setattr(service, "_window_screenshot", failing_shot)
    res_failed_shot = await service.execute_actions(sandbox, req_with_shot)
    assert res_failed_shot.executed == 1
    assert res_failed_shot.ok is False
    assert res_failed_shot.screenshot_after is True
    assert res_failed_shot.screenshot is None
    assert any("screenshot_after failed" in err for err in res_failed_shot.errors)
