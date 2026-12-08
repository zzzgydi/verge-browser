from __future__ import annotations

import importlib.util
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.models.sandbox import BrowserEngine, RuntimeEndpoint, SandboxKind, SandboxRecord, SandboxStatus
from app.schemas.command import BrowserCommand
from app.schemas.state import CookieItem, ImportStateRequest, SessionState
from app.services.state import StateService

SENTINEL = "CAMOUFOX_SECRET_SENTINEL_555"

_WORKER_PATH = Path(__file__).resolve().parents[2] / "apps" / "runtime-common" / "camoufox_worker.py"
_SPEC = importlib.util.spec_from_file_location("camoufox_worker_mod", _WORKER_PATH)
assert _SPEC and _SPEC.loader
camoufox_worker = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(camoufox_worker)


def _sandbox() -> SandboxRecord:
    root = Path("test-artifacts") / "state-camoufox"
    return SandboxRecord(
        id="sb_fox_state",
        kind=SandboxKind.XVFB_VNC,
        browser_engine=BrowserEngine.CAMOUFOX,
        status=SandboxStatus.RUNNING,
        workspace_dir=root / "workspace",
        downloads_dir=root / "workspace" / "downloads",
        uploads_dir=root / "workspace" / "uploads",
        browser_profile_dir=root / "workspace" / "browser-profile",
        container_id="cid-fox-state",
        runtime=RuntimeEndpoint(host="127.0.0.1", cdp_port=9223, display=":99"),
        metadata={},
    )


def test_worker_line_limit_accepts_over_1mib_and_rejects_over_16mib() -> None:
    # > 1 MiB payload succeeds (previously failed at 1 MiB)
    big_payload = {"action": "state_import", "params": {"blob": "x" * (2 * 1024 * 1024)}}
    raw_ok = (json.dumps(big_payload) + "\n").encode("utf-8")
    assert len(raw_ok) > 1024 * 1024
    parsed = camoufox_worker.read_command_line(BytesIO(raw_ok))
    assert parsed["action"] == "state_import"

    # > 16 MiB payload rejected with explicit error
    oversized = b"{" + b"a" * (16 * 1024 * 1024) + b"}\n"
    with pytest.raises(ValueError, match="payload exceeds worker line limit"):
        camoufox_worker.read_command_line(BytesIO(oversized))

    # Missing trailing newline rejected rather than truncated parse
    no_newline = b'{"action": "status"}'
    with pytest.raises(ValueError, match="payload exceeds worker line limit"):
        camoufox_worker.read_command_line(BytesIO(no_newline))


class _FakePage:
    def __init__(self, url: str = "about:blank", *, closed: bool = False, actual_origin: str | None = None) -> None:
        self.url = url
        self._actual_origin = actual_origin
        self._closed = closed
        self.closed_called = False
        self.brought_to_front = False
        self.routes: list[tuple[str, object]] = []
        self.evaluated: list[tuple[str, object]] = []
        self.goto_urls: list[str] = []
        self.goto_timeouts: list[int | None] = []

    def is_closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True
        self.closed_called = True

    def bring_to_front(self) -> None:
        self.brought_to_front = True

    def route(self, pattern: str, handler) -> None:
        self.routes.append((pattern, handler))

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int | None = None) -> None:
        del wait_until
        self.goto_urls.append(url)
        self.goto_timeouts.append(timeout)
        self.url = url
        # Simulate intercepted route firing for the document request
        for _, handler in self.routes:
            fulfilled: list[dict] = []
            aborted: list[bool] = []
            route = SimpleNamespace(
                request=SimpleNamespace(url=url),
                fulfill=lambda **kw: fulfilled.append(kw),
                abort=lambda: aborted.append(True),
            )
            handler(route)
            assert len(fulfilled) == 1 and fulfilled[0]["status"] == 200
            assert not aborted

    def evaluate(self, script: str, arg=None):
        self.evaluated.append((script, arg))
        if isinstance(arg, list) and len(arg) == 2 and isinstance(arg[0], str) and isinstance(arg[1], list):
            expected_origin, pairs = arg
            current_origin = self._actual_origin or camoufox_worker._extract_origin(self.url)
            if current_origin != expected_origin:
                return {"ok": False}
            return {"ok": True, "count": len(pairs)}
        return {"ok": True, "count": 0}


class _FakeContext:
    def __init__(self, pages: list[_FakePage]) -> None:
        self.pages = pages
        self.cleared = False
        self.added_cookies: list[dict] = []
        self.created_pages: list[_FakePage] = []

    def storage_state(self) -> dict:
        return {
            "cookies": [
                {"name": "sid", "value": "v1", "domain": ".example.com", "path": "/", "expires": -1, "httpOnly": True, "secure": True, "sameSite": "Lax"}
            ],
            "origins": [
                {"origin": "https://example.com", "localStorage": [{"name": "k", "value": "v"}]}
            ],
        }

    def clear_cookies(self) -> None:
        self.cleared = True

    def add_cookies(self, cookies: list[dict]) -> None:
        if len(cookies) > 1:
            raise RuntimeError(f"batch failed {SENTINEL}")
        if cookies[0]["name"] == "bad":
            raise RuntimeError(f"bad cookie {SENTINEL}")
        self.added_cookies.extend(cookies)

    def new_page(self) -> _FakePage:
        page = _FakePage("about:blank")
        self.created_pages.append(page)
        self.pages.append(page)
        return page


class _FakeRefRegistry:
    pass


def test_camoufox_handle_state_export() -> None:
    pages = [
        _FakePage("https://example.com/a"),
        _FakePage("https://closed.example.com/", closed=True),
        _FakePage("about:blank"),
    ]
    ctx = _FakeContext(pages)

    res = camoufox_worker.handle_state_export(ctx, {"include_local_storage": True})
    assert res["urls"] == ["https://example.com/a"]
    assert len(res["cookies"]) == 1
    assert len(res["origins"]) == 1

    res_no_ls = camoufox_worker.handle_state_export(ctx, {"include_local_storage": False})
    assert res_no_ls["origins"] == []


def test_camoufox_handle_state_import() -> None:
    open_page = _FakePage("https://open.example.com/home")
    ctx = _FakeContext([open_page])
    tab_state = SimpleNamespace(page=open_page, refs="old-refs")
    manager = SimpleNamespace(state=lambda _tab: tab_state)
    view = SimpleNamespace(tab="default", _manager=manager, get_page=lambda create=True: open_page)

    origins = [
        {"origin": "https://open.example.com", "localStorage": [{"name": "k0", "value": "v0"}]},
    ] + [
        {"origin": f"https://u{i}.example.com", "localStorage": [{"name": f"k{i}", "value": SENTINEL}]}
        for i in range(11)
    ]

    result = camoufox_worker.handle_state_import(
        ctx,
        view,
        {
            "mode": "replace",
            "cookies": [
                {"name": "ok_sess", "value": SENTINEL, "domain": ".example.com", "expires": -1},
                {"name": "bad", "value": SENTINEL, "domain": ".example.com", "expires": 1893456000},
            ],
            "origins": origins,
            "restore_url": "https://open.example.com/after",
            "inject_local_storage": True,
        },
        _FakeRefRegistry,
    )

    assert ctx.cleared is True
    assert result["cookies_imported"] == 1
    assert result["cookies_failed"] == 1
    assert "expires" not in ctx.added_cookies[0]
    assert result["origins_imported"] == 11  # 1 open + 10 unopened
    assert result["origins_skipped"] == 1  # 11th unopened skipped
    assert result["local_storage_items_imported"] == 11
    assert result["restored_url"] == "https://open.example.com/after"
    assert len(ctx.created_pages) == 10
    assert all(p.closed_called for p in ctx.created_pages)
    assert isinstance(tab_state.refs, _FakeRefRegistry)
    assert open_page.brought_to_front is True
    assert all(SENTINEL not in w for w in result["warnings"])
    assert any("bad" in w and ".example.com" in w for w in result["warnings"])


@pytest.mark.asyncio
async def test_state_service_dispatches_camoufox_with_60s_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    service = StateService()
    sb = _sandbox()
    captured: list[tuple[str, dict, int]] = []

    def fake_control(container_id: str, command: dict, timeout: int = 35) -> dict:
        captured.append((container_id, command, timeout))
        if command["action"] == "state_export":
            return {"cookies": [], "origins": [], "urls": ["https://example.com/"]}
        return {
            "mode": "merge",
            "cookies_imported": 1,
            "cookies_failed": 0,
            "origins_imported": 0,
            "origins_skipped": 0,
            "local_storage_items_imported": 0,
            "restored_url": None,
            "warnings": [],
        }

    monkeypatch.setattr("app.services.state.docker_adapter.camoufox_control", fake_control)

    exported = await service.export_state(sb, include_local_storage=False)
    assert exported.browser_engine == "camoufox"
    assert captured[0] == ("cid-fox-state", {"action": "state_export", "params": {"include_local_storage": False}}, 60)

    req = ImportStateRequest(
        state=SessionState(cookies=[CookieItem(name="sid", value="v", domain=".example.com")]),
        mode="merge",
    )
    imported = await service.import_state(sb, req)
    assert imported.cookies_imported == 1
    assert captured[1][0] == "cid-fox-state"
    assert captured[1][1]["action"] == "state_import"
    assert captured[1][2] == 60


@pytest.mark.parametrize("action", ["state_export", "state_import"])
def test_browser_command_schema_rejects_state_actions(action: str) -> None:
    with pytest.raises(ValidationError):
        BrowserCommand.model_validate({"action": action})


def test_camoufox_import_skips_chips_partitioned_cookies_and_falls_back_on_origin_race() -> None:
    # Open page claims to be on target.example.com when scanned, but actual window.location.origin navigated to evil.test
    raced_page = _FakePage("https://target.example.com/home", actual_origin="https://evil.test")
    ctx = _FakeContext([raced_page])
    tab_state = SimpleNamespace(page=raced_page, refs="old-refs")
    manager = SimpleNamespace(state=lambda _tab: tab_state)
    view = SimpleNamespace(tab="default", _manager=manager, get_page=lambda create=True: raced_page)

    result = camoufox_worker.handle_state_import(
        ctx,
        view,
        {
            "mode": "merge",
            "cookies": [
                {
                    "name": "__Host-chips",
                    "value": SENTINEL,
                    "domain": "target.example.com",
                    "secure": True,
                    "partitionKey": {"topLevelSite": "https://top.example", "hasCrossSiteAncestor": False},
                },
                {"name": "normal", "value": "ok", "domain": ".example.com"},
            ],
            "origins": [
                {
                    "origin": "HTTPS://TARGET.EXAMPLE.COM:443",
                    "localStorage": [{"name": "tok", "value": SENTINEL}],
                }
            ],
            "inject_local_storage": True,
        },
        _FakeRefRegistry,
    )

    assert result["cookies_imported"] == 1
    assert result["cookies_failed"] == 1
    assert [c["name"] for c in ctx.added_cookies] == ["normal"]
    assert any("partitionKey" in w and "__Host-chips" in w for w in result["warnings"])
    assert all(SENTINEL not in w for w in result["warnings"])
    # Open page rejected write -> fell back to temporary isolated page
    assert result["origins_imported"] == 1
    assert len(ctx.created_pages) == 1
    assert ctx.created_pages[0].goto_urls == ["https://target.example.com/"]
    assert ctx.created_pages[0].closed_called is True


def test_camoufox_import_enforces_total_navigation_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _FakeContext([])
    view = SimpleNamespace(tab="default", _manager=None, get_page=lambda create=True: None)
    # Simulate clock advancing 3s per monotonic() call with a 5s budget
    ticks = iter([0.0, 0.0, 3.0, 6.0, 9.0])
    monkeypatch.setattr(camoufox_worker.time, "monotonic", lambda: next(ticks))

    result = camoufox_worker.handle_state_import(
        ctx,
        view,
        {
            "mode": "merge",
            "cookies": [],
            "origins": [
                {"origin": f"https://u{i}.example.com", "localStorage": [{"name": "k", "value": "v"}]}
                for i in range(4)
            ],
            "inject_local_storage": True,
        },
        _FakeRefRegistry,
        nav_budget_sec=5.0,
    )
    assert result["origins_imported"] == 2
    assert result["origins_skipped"] == 2
    assert len(ctx.created_pages) == 2
    assert ctx.created_pages[0].goto_timeouts == [5000]
    assert ctx.created_pages[1].goto_timeouts == [2000]
    assert sum("navigation time budget exhausted" in w for w in result["warnings"]) == 2


def test_camoufox_send_response_swallows_broken_pipe_without_crashing_worker() -> None:
    class BrokenConn:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        def sendall(self, _data: bytes) -> None:
            raise self._exc

    camoufox_worker._send_response(BrokenConn(BrokenPipeError("broken pipe")), {"success": True, "data": {}})
    camoufox_worker._send_response(BrokenConn(ConnectionResetError("reset")), {"success": True, "data": {}})


def test_camoufox_extract_origin_canonicalization() -> None:
    assert camoufox_worker._extract_origin("HTTPS://EXAMPLE.COM:443/path") == "https://example.com"
    assert camoufox_worker._extract_origin("HTTP://EXAMPLE.COM:80/a") == "http://example.com"
    assert camoufox_worker._extract_origin("https://例子.测试:443/x") == "https://xn--fsqu00a.xn--0zwm56d"
    assert camoufox_worker._extract_origin("http://[::1]:80/x") == "http://[::1]"
    assert camoufox_worker._extract_origin("https://example.com:8443/x") == "https://example.com:8443"


@pytest.mark.asyncio
async def test_camoufox_export_truncates_oversized_state_without_validation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StateService()
    sb = _sandbox()

    def fake_control(_container_id: str, _command: dict, timeout: int = 35) -> dict:
        del timeout
        return {
            "cookies": [{"name": f"c{i}", "value": SENTINEL, "domain": ".example.com"} for i in range(5005)],
            "origins": [
                {"origin": f"https://o{i}.example.com", "localStorage": [{"name": "k", "value": SENTINEL}]}
                for i in range(210)
            ],
            "urls": [f"https://u{i}.example.com/" for i in range(210)],
        }

    monkeypatch.setattr("app.services.state.docker_adapter.camoufox_control", fake_control)
    exported = await service.export_state(sb, include_local_storage=True)
    assert len(exported.cookies) == 5000
    assert len(exported.origins) == 200
    assert len(exported.urls) == 200
