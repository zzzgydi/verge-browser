from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.models.sandbox import RuntimeEndpoint, SandboxKind, SandboxRecord, SandboxStatus
from app.services.browser import BrowserService
from app.services.lifecycle import SandboxLifecycleService
from app.services.session import SessionService
from app.utils.ws import connect_internal_ws


def _sandbox(*, port: int, kind: SandboxKind = SandboxKind.XVFB_VNC) -> SandboxRecord:
    root = Path("test-artifacts") / "verge-browser"
    return SandboxRecord(
        id="sb_direct",
        kind=kind,
        status=SandboxStatus.RUNNING,
        workspace_dir=root / "workspace",
        downloads_dir=root / "workspace" / "downloads",
        uploads_dir=root / "workspace" / "uploads",
        browser_profile_dir=root / "workspace" / "browser-profile",
        container_id="cid-direct",
        runtime=RuntimeEndpoint(host="127.0.0.1", cdp_port=port, session_port=port, display=":100"),
        metadata={},
    )


async def _start_local_http_server():
    seen_paths: list[str] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            first_line = raw.split(b"\r\n", 1)[0].decode("latin-1")
            path = first_line.split(" ")[1]
            seen_paths.append(path)
            if path == "/json/version":
                body = json.dumps(
                    {
                        "Browser": "Chromium/120.0",
                        "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/direct",
                    }
                ).encode("utf-8")
                content_type = "application/json"
            else:
                body = b"<html>ok</html>"
                content_type = "text/html"
            response = (
                f"HTTP/1.1 200 OK\r\n"
                f"Content-Type: {content_type}\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("latin-1") + body
            writer.write(response)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port, seen_paths


@pytest.mark.asyncio
async def test_internal_http_clients_bypass_process_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Point all proxy env vars at an unreachable port; if trust_env=False were missing,
    # httpx would try to connect through 127.0.0.1:1 and fail.
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(key, "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    server, port, seen_paths = await _start_local_http_server()
    try:
        sandbox = _sandbox(port=port)

        lifecycle = SandboxLifecycleService()
        assert await lifecycle._session_ready(sandbox) is True

        browser = BrowserService()
        exec_called = False

        def unexpected_exec(_sandbox: SandboxRecord) -> dict:
            nonlocal exec_called
            exec_called = True
            return {}

        monkeypatch.setattr(browser, "_browser_version_via_exec", unexpected_exec)
        version = await browser.browser_version(sandbox)
        assert exec_called is False
        assert version["Browser"] == "Chromium/120.0"
        assert version["webSocketDebuggerUrl"] == f"ws://127.0.0.1:{port}/devtools/browser/direct"

        session = SessionService()
        proxied = await session.proxy_http(sandbox, "vnc.html")
        assert proxied.status_code == 200
        assert proxied.body == b"<html>ok</html>"

        assert seen_paths == ["/vnc.html", "/json/version", "/vnc.html"]
    finally:
        server.close()
        await server.wait_closed()


def test_connect_internal_ws_handles_websockets_14_and_15_signatures() -> None:
    calls_15: list[tuple[str, dict]] = []
    calls_14: list[tuple[str, dict]] = []

    def ws15_connect(uri: str, *, proxy=True, ping_interval=None):
        calls_15.append((uri, {"proxy": proxy, "ping_interval": ping_interval}))
        return "ws15-conn"

    def ws14_connect(uri: str, *, ping_interval=None):
        calls_14.append((uri, {"ping_interval": ping_interval}))
        return "ws14-conn"

    assert connect_internal_ws("ws://127.0.0.1:9222/ws", connect_fn=ws15_connect, ping_interval=20) == "ws15-conn"
    assert calls_15 == [("ws://127.0.0.1:9222/ws", {"proxy": None, "ping_interval": 20})]

    assert connect_internal_ws("ws://127.0.0.1:9222/ws", connect_fn=ws14_connect, ping_interval=20) == "ws14-conn"
    assert calls_14 == [("ws://127.0.0.1:9222/ws", {"ping_interval": 20})]


@pytest.mark.asyncio
async def test_browser_version_exec_urllib_fallback_bypasses_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    server, port, seen_paths = await _start_local_http_server()
    try:
        captured_script: list[str] = []

        def fake_exec_shell(_cid: str, script: str, **_kwargs):
            captured_script.append(script)
            # Run the embedded python snippet with unreachable proxy env vars and target our local server port.
            marker = "python3 - <<'PY'\n"
            py_code = script.split(marker, 1)[1].rsplit("\nPY", 1)[0].replace("9222", str(port))
            env = {
                "HTTP_PROXY": "http://127.0.0.1:1",
                "HTTPS_PROXY": "http://127.0.0.1:1",
                "http_proxy": "http://127.0.0.1:1",
                "https_proxy": "http://127.0.0.1:1",
            }
            return subprocess.run(
                [sys.executable, "-c", py_code],
                check=False,
                capture_output=True,
                text=True,
                env=env,
                timeout=5,
            )

        monkeypatch.setattr("app.services.browser.docker_adapter.exec_shell", fake_exec_shell)
        browser = BrowserService()
        payload = await asyncio.to_thread(browser._browser_version_via_exec, _sandbox(port=port))
        assert captured_script
        assert "ProxyHandler({})" in captured_script[0]
        assert payload["Browser"] == "Chromium/120.0"
        assert seen_paths == ["/json/version"]
    finally:
        server.close()
        await server.wait_closed()
