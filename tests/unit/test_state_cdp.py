from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from app.models.sandbox import BrowserEngine, RuntimeEndpoint, SandboxKind, SandboxRecord, SandboxStatus
from app.schemas.state import CookieItem, ImportStateRequest, LocalStorageItem, OriginState, SessionState
from app.services.browser import CdpClient
from app.services.state import StateCdpClient, StateService, _to_cdp_cookie

SENTINEL = "CDP_SECRET_SENTINEL_777"


def _sandbox(engine: BrowserEngine = BrowserEngine.CHROMIUM) -> SandboxRecord:
    root = Path("test-artifacts") / "state-cdp"
    return SandboxRecord(
        id="sb_cdp_state",
        kind=SandboxKind.XVFB_VNC,
        browser_engine=engine,
        status=SandboxStatus.RUNNING,
        workspace_dir=root / "workspace",
        downloads_dir=root / "workspace" / "downloads",
        uploads_dir=root / "workspace" / "uploads",
        browser_profile_dir=root / "workspace" / "browser-profile",
        container_id="cid-cdp-state",
        runtime=RuntimeEndpoint(host="127.0.0.1", cdp_port=9223, display=":99"),
        metadata={},
    )


def test_to_cdp_cookie_mapping_rules() -> None:
    # Session domain cookie: expires <= 0 omitted, domain + path kept
    domain_cookie = _to_cdp_cookie(
        CookieItem(name="sid", value="v", domain=".example.com", path="/app", expires=-1, httpOnly=True, secure=True, sameSite="Lax")
    )
    assert "expires" not in domain_cookie
    assert domain_cookie["domain"] == ".example.com"
    assert domain_cookie["path"] == "/app"
    assert "url" not in domain_cookie

    # expires == 0 also omitted
    zero_exp = _to_cdp_cookie(CookieItem(name="z", value="v", domain=".example.com", expires=0))
    assert "expires" not in zero_exp

    # Persistent cookie keeps expires
    pers = _to_cdp_cookie(CookieItem(name="p", value="v", domain=".example.com", expires=1893456000))
    assert pers["expires"] == 1893456000

    # Host-only __Host- cookie uses url and omits domain
    host_cookie = _to_cdp_cookie(
        CookieItem(name="__Host-tok", value="v", domain="app.example.com", path="/", secure=True, httpOnly=True)
    )
    assert "domain" not in host_cookie
    assert host_cookie["url"] == "https://app.example.com/"

    # Non-secure host-only cookie uses http://
    http_host = _to_cdp_cookie(
        CookieItem(name="plain", value="v", domain="local.test", path="/api", secure=False)
    )
    assert "domain" not in http_host
    assert http_host["url"] == "http://local.test/api"

    # CHIPS partitionKey preserved as-is
    chips_cookie = _to_cdp_cookie(
        CookieItem(
            name="__Host-chips",
            value="v",
            domain="embed.example.com",
            path="/",
            secure=True,
            partitionKey={"topLevelSite": "https://top.example", "hasCrossSiteAncestor": False},
        )
    )
    assert chips_cookie["partitionKey"] == {"topLevelSite": "https://top.example", "hasCrossSiteAncestor": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [BrowserEngine.CHROMIUM, BrowserEngine.FINGERPRINT_CHROMIUM, BrowserEngine.CLOAKBROWSER])
async def test_cdp_export_cookies_urls_and_local_storage(engine: BrowserEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    service = StateService()
    sb = _sandbox(engine)

    async def fake_version(_sb):
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/browser/1"}

    monkeypatch.setattr("app.services.state.browser_service.upstream_browser_version", fake_version)

    calls: list[tuple[str, dict[str, Any], str | None]] = []

    class FakeCdp:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def call(self, method: str, params=None, *, session_id=None):
            calls.append((method, params or {}, session_id))
            if method == "Storage.getCookies":
                return {
                    "cookies": [
                        {"name": "sess", "value": "a", "domain": ".example.com", "path": "/", "session": True, "expires": 12345},
                        {"name": "pers", "value": "b", "domain": "app.example.com", "path": "/", "session": False, "expires": 1893456000, "sameSite": "None"},
                    ]
                }
            if method == "Target.getTargets":
                return {
                    "targetInfos": [
                        {"targetId": "t1", "type": "page", "url": "https://example.com/a"},
                        {"targetId": "t2", "type": "page", "url": "https://example.com/b"},  # duplicate origin
                        {"targetId": "t3", "type": "page", "url": "https://broken.example.com/"},
                        {"targetId": "t4", "type": "page", "url": "about:blank"},
                        {"targetId": "t5", "type": "service_worker", "url": "https://sw.example.com/sw.js"},
                    ]
                }
            if method == "Target.attachToTarget":
                return {"sessionId": f"s-{params['targetId']}"}
            if method == "Runtime.evaluate":
                if session_id == "s-t3":
                    raise RuntimeError("origin unreadable")
                return {
                    "result": {
                        "value": {
                            "origin": "https://example.com",
                            "items": [{"name": "theme", "value": "dark"}],
                        }
                    }
                }
            return {}

    monkeypatch.setattr(service, "_cdp_client", lambda _ws: FakeCdp())

    state = await service.export_state(sb, include_local_storage=True)
    assert state.version == 1
    assert state.browser_engine == engine.value
    assert state.urls == ["https://example.com/a", "https://example.com/b", "https://broken.example.com/"]
    assert len(state.cookies) == 2
    assert state.cookies[0].expires == -1
    assert state.cookies[1].expires == 1893456000
    assert state.cookies[1].sameSite == "None"
    assert len(state.origins) == 1
    assert state.origins[0].origin == "https://example.com"
    assert state.origins[0].localStorage[0].name == "theme"

    # All attached targets must be detached in finally even when t3 raised
    detached = [p["sessionId"] for m, p, _ in calls if m == "Target.detachFromTarget"]
    assert detached == ["s-t1", "s-t2", "s-t3"]

    # include_local_storage=False skips attach/evaluate
    calls.clear()
    state_no_ls = await service.export_state(sb, include_local_storage=False)
    assert state_no_ls.origins == []
    assert not any(m == "Target.attachToTarget" for m, _, _ in calls)


@pytest.mark.asyncio
async def test_cdp_import_replace_fallback_sanitized_warnings_and_origin_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    service = StateService()
    sb = _sandbox()

    async def fake_version(_sb):
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/browser/1"}

    monkeypatch.setattr("app.services.state.browser_service.upstream_browser_version", fake_version)

    calls: list[tuple[str, dict[str, Any], str | None]] = []
    navigated_origins: list[str] = []
    closed_targets: list[str] = []

    class FakeCdp:
        def __init__(self):
            self._t = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def call(self, method: str, params=None, *, session_id=None):
            params = params or {}
            calls.append((method, params, session_id))
            if method == "Storage.setCookies":
                cookies = params["cookies"]
                if len(cookies) > 1:
                    raise RuntimeError(f"batch failed with {SENTINEL}")
                if cookies[0]["name"] == "bad_cookie":
                    raise RuntimeError(f"bad cookie value {SENTINEL}")
                return {}
            if method == "Target.getTargets":
                return {
                    "targetInfos": [
                        {"targetId": "open-1", "type": "page", "url": "https://open.example.com/page"},
                    ]
                }
            if method == "Target.createTarget":
                self._t += 1
                return {"targetId": f"temp-{self._t}"}
            if method == "Target.attachToTarget":
                return {"sessionId": f"sess-{params['targetId']}"}
            if method == "Target.closeTarget":
                closed_targets.append(params["targetId"])
                return {}
            if method == "Runtime.evaluate":
                return {"result": {"value": {"ok": True, "count": 1}}}
            if method == "Page.navigate":
                return {"frameId": "f1"}
            return {}

        async def navigate_with_empty_html(self, *, session_id: str, origin: str, timeout_sec: float = 10.0):
            del session_id, timeout_sec
            navigated_origins.append(origin)

    monkeypatch.setattr(service, "_cdp_client", lambda _ws: FakeCdp())

    origins = [
        OriginState(origin="https://open.example.com", localStorage=[LocalStorageItem(name="k0", value="v0")]),
    ] + [
        OriginState(origin=f"https://u{i}.example.com", localStorage=[LocalStorageItem(name=f"k{i}", value=SENTINEL)])
        for i in range(12)
    ]
    req = ImportStateRequest(
        state=SessionState(
            cookies=[
                CookieItem(name="good_cookie", value=SENTINEL, domain=".example.com"),
                CookieItem(name="bad_cookie", value=SENTINEL, domain=".example.com"),
            ],
            origins=origins,
        ),
        mode="replace",
        restore_url="https://open.example.com/dashboard",
        inject_local_storage=True,
    )

    resp = await service.import_state(sb, req)
    assert any(m == "Storage.clearCookies" for m, _, _ in calls)
    assert resp.cookies_imported == 1
    assert resp.cookies_failed == 1
    assert resp.origins_imported == 11  # 1 open + 10 unopened
    assert resp.origins_skipped == 2  # 11th & 12th unopened origins skipped
    assert resp.local_storage_items_imported == 11
    assert resp.restored_url == "https://open.example.com/dashboard"
    assert len(navigated_origins) == 10
    assert len(closed_targets) == 10
    assert all(SENTINEL not in w for w in resp.warnings)
    assert any("bad_cookie" in w and ".example.com" in w for w in resp.warnings)
    assert any("limit of 10 unopened origins" in w for w in resp.warnings)


@pytest.mark.asyncio
async def test_state_cdp_client_navigate_with_empty_html_intercepts_all_requests() -> None:
    sent: list[dict[str, Any]] = []
    incoming: asyncio.Queue[str] = asyncio.Queue()

    class FakeWs:
        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            sent.append(msg)
            method = msg.get("method")
            msg_id = msg.get("id")
            sid = msg.get("sessionId")
            if method in {"Page.enable", "Fetch.enable", "Fetch.fulfillRequest", "Fetch.failRequest"}:
                await incoming.put(json.dumps({"id": msg_id, "result": {}}))
            elif method == "Page.navigate":
                # Emit paused request for target origin, a third-party request, navigate result, and load event
                await incoming.put(
                    json.dumps(
                        {
                            "method": "Fetch.requestPaused",
                            "sessionId": sid,
                            "params": {"requestId": "req-doc", "request": {"url": "https://app.example.com/"}},
                        }
                    )
                )
                await incoming.put(
                    json.dumps(
                        {
                            "method": "Fetch.requestPaused",
                            "sessionId": sid,
                            "params": {"requestId": "req-ext", "request": {"url": "https://tracker.evil.com/p.js"}},
                        }
                    )
                )
                await incoming.put(json.dumps({"id": msg_id, "result": {"frameId": "f1"}}))
                await incoming.put(json.dumps({"method": "Page.domContentEventFired", "sessionId": sid, "params": {}}))

        async def recv(self) -> str:
            return await incoming.get()

        async def close(self) -> None:
            return None

    cdp = StateCdpClient("ws://127.0.0.1:9223/devtools/browser/1")
    cdp._ws = FakeWs()

    await cdp.navigate_with_empty_html(session_id="s-1", origin="https://app.example.com")

    methods = [m["method"] for m in sent]
    assert "Fetch.enable" in methods
    fulfills = [m for m in sent if m["method"] == "Fetch.fulfillRequest"]
    fails = [m for m in sent if m["method"] == "Fetch.failRequest"]
    assert len(fulfills) == 1
    assert fulfills[0]["params"]["requestId"] == "req-doc"
    assert fulfills[0]["params"]["responseCode"] == 200
    assert len(fails) == 1
    assert fails[0]["params"]["requestId"] == "req-ext"


@pytest.mark.asyncio
async def test_cdp_export_uses_runtime_origin_on_navigation_race_and_truncates_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StateService()
    sb = _sandbox()

    async def fake_version(_sb):
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/browser/1"}

    monkeypatch.setattr("app.services.state.browser_service.upstream_browser_version", fake_version)

    class FakeCdp:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def call(self, method: str, params=None, *, session_id=None):
            params = params or {}
            if method == "Storage.getCookies":
                cookies = [
                    {
                        "name": f"c{i}",
                        "value": SENTINEL,
                        "domain": ".example.com",
                        "path": "/",
                        "partitionKey": {"topLevelSite": "https://top.example", "hasCrossSiteAncestor": False}
                        if i == 0
                        else None,
                    }
                    for i in range(5005)
                ]
                return {"cookies": cookies}
            if method == "Target.getTargets":
                targets = [
                    {"targetId": "t-raced", "type": "page", "url": "https://stale.example.com/"},
                    {"targetId": "t-blank", "type": "page", "url": "https://gone.example.com/"},
                ] + [
                    {"targetId": f"t-{i}", "type": "page", "url": f"https://o{i}.example.com/"}
                    for i in range(210)
                ]
                return {"targetInfos": targets}
            if method == "Target.attachToTarget":
                return {"sessionId": f"s-{params['targetId']}"}
            if method == "Runtime.evaluate":
                if session_id == "s-t-raced":
                    # Tab navigated to actual.example.com after Target.getTargets snapshot
                    return {
                        "result": {
                            "value": {
                                "origin": "https://actual.example.com",
                                "items": [{"name": "tok", "value": SENTINEL}],
                            }
                        }
                    }
                if session_id == "s-t-blank":
                    return {"result": {"value": {"origin": "null", "items": [{"name": "x", "value": "y"}]}}}
                idx = session_id.removeprefix("s-t-")
                return {
                    "result": {
                        "value": {
                            "origin": f"https://o{idx}.example.com",
                            "items": [{"name": "k", "value": SENTINEL}],
                        }
                    }
                }
            return {}

    monkeypatch.setattr(service, "_cdp_client", lambda _ws: FakeCdp())

    state = await service.export_state(sb, include_local_storage=True)
    assert len(state.cookies) == 5000
    assert state.cookies[0].partitionKey == {"topLevelSite": "https://top.example", "hasCrossSiteAncestor": False}
    assert len(state.urls) == 200
    assert len(state.origins) == 200
    origin_urls = [o.origin for o in state.origins]
    assert "https://actual.example.com" in origin_urls
    assert "https://stale.example.com" not in origin_urls
    assert "https://gone.example.com" not in origin_urls


@pytest.mark.asyncio
async def test_cdp_import_falls_back_to_temp_tab_when_open_tab_navigated(monkeypatch: pytest.MonkeyPatch) -> None:
    service = StateService()
    sb = _sandbox()

    async def fake_version(_sb):
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/browser/1"}

    monkeypatch.setattr("app.services.state.browser_service.upstream_browser_version", fake_version)

    navigated_origins: list[str] = []
    closed_targets: list[str] = []
    set_cookie_batches: list[list[dict[str, Any]]] = []

    class FakeCdp:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def call(self, method: str, params=None, *, session_id=None):
            params = params or {}
            if method == "Storage.setCookies":
                set_cookie_batches.append(params["cookies"])
                return {}
            if method == "Target.getTargets":
                return {
                    "targetInfos": [
                        {"targetId": "open-raced", "type": "page", "url": "https://target.example.com/"},
                    ]
                }
            if method == "Target.createTarget":
                return {"targetId": "temp-safe-1"}
            if method == "Target.attachToTarget":
                return {"sessionId": f"s-{params['targetId']}"}
            if method == "Target.closeTarget":
                closed_targets.append(params["targetId"])
                return {}
            if method == "Runtime.evaluate":
                if session_id == "s-open-raced":
                    # Existing tab navigated away -> script atomically rejects write
                    return {"result": {"value": {"ok": False}}}
                return {"result": {"value": {"ok": True, "count": 1}}}
            return {}

        async def navigate_with_empty_html(self, *, session_id: str, origin: str, timeout_sec: float = 10.0):
            del session_id, timeout_sec
            navigated_origins.append(origin)

    monkeypatch.setattr(service, "_cdp_client", lambda _ws: FakeCdp())

    req = ImportStateRequest(
        state=SessionState(
            cookies=[
                CookieItem(
                    name="__Host-chips",
                    value=SENTINEL,
                    domain="target.example.com",
                    secure=True,
                    partitionKey={"topLevelSite": "https://top.example", "hasCrossSiteAncestor": False},
                )
            ],
            origins=[
                OriginState(
                    origin="https://target.example.com",
                    localStorage=[LocalStorageItem(name="auth", value=SENTINEL)],
                )
            ],
        )
    )
    resp = await service.import_state(sb, req)
    assert resp.origins_imported == 1
    assert resp.origins_skipped == 0
    assert navigated_origins == ["https://target.example.com"]
    assert closed_targets == ["temp-safe-1"]
    assert set_cookie_batches[0][0]["partitionKey"] == {
        "topLevelSite": "https://top.example",
        "hasCrossSiteAncestor": False,
    }


@pytest.mark.asyncio
async def test_cdp_client_call_enforces_overall_deadline_under_noisy_events() -> None:
    class NoisyWs:
        async def send(self, _raw: str) -> None:
            return None

        async def recv(self) -> str:
            await asyncio.sleep(0.02)
            return json.dumps({"method": "Log.entryAdded", "params": {}})

    cdp = CdpClient("ws://127.0.0.1:9223/devtools/browser/1", timeout_sec=0.08)
    cdp._ws = NoisyWs()
    with pytest.raises(RuntimeError, match="cdp call timed out"):
        await cdp.call("Storage.getCookies")


@pytest.mark.asyncio
async def test_navigate_with_empty_html_ignores_stale_load_before_document_fulfilled() -> None:
    incoming: asyncio.Queue[str] = asyncio.Queue()
    sent: list[dict[str, Any]] = []

    class FakeWs:
        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            sent.append(msg)
            method = msg.get("method")
            msg_id = msg.get("id")
            sid = msg.get("sessionId")
            if method in {"Page.enable", "Fetch.enable", "Fetch.fulfillRequest"}:
                await incoming.put(json.dumps({"id": msg_id, "result": {}}))
            elif method == "Page.navigate":
                # Stale load event from about:blank arrives BEFORE document request is paused/fulfilled
                await incoming.put(json.dumps({"method": "Page.loadEventFired", "sessionId": sid, "params": {}}))
                await incoming.put(json.dumps({"id": msg_id, "result": {"frameId": "f-main"}}))
                await incoming.put(
                    json.dumps(
                        {
                            "method": "Fetch.requestPaused",
                            "sessionId": sid,
                            "params": {
                                "requestId": "req-main",
                                "resourceType": "Document",
                                "request": {"url": "https://app.example.com/"},
                            },
                        }
                    )
                )
                await incoming.put(
                    json.dumps(
                        {
                            "method": "Page.frameStoppedLoading",
                            "sessionId": sid,
                            "params": {"frameId": "f-main"},
                        }
                    )
                )

        async def recv(self) -> str:
            return await incoming.get()

    cdp = StateCdpClient("ws://127.0.0.1:9223/devtools/browser/1")
    cdp._ws = FakeWs()
    await cdp.navigate_with_empty_html(session_id="s-1", origin="https://app.example.com")
    fulfills = [m for m in sent if m["method"] == "Fetch.fulfillRequest"]
    assert len(fulfills) == 1
    assert fulfills[0]["params"]["requestId"] == "req-main"
