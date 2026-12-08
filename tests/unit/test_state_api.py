from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.config import get_settings
from app.main import app
from app.models.sandbox import BrowserEngine, RuntimeEndpoint, SandboxKind, SandboxRecord, SandboxStatus
from app.schemas.state import CookieItem, ImportStateResponse, SessionState
from app.services.registry import registry
from app.services.state import state_service

client = TestClient(app)
AUTH_HEADERS = {"Authorization": "Bearer dev-admin-token"}
SENTINEL = "SUPER_SECRET_SENTINEL_VALUE_98765"


def _make_sandbox(
    sandbox_id: str = "sb_state_api",
    *,
    status: SandboxStatus = SandboxStatus.RUNNING,
    container_id: str | None = "cid-state-api",
    engine: BrowserEngine = BrowserEngine.CHROMIUM,
) -> SandboxRecord:
    root = Path("test-artifacts") / "state-api" / sandbox_id
    return SandboxRecord(
        id=sandbox_id,
        kind=SandboxKind.XVFB_VNC,
        browser_engine=engine,
        status=status,
        workspace_dir=root / "workspace",
        downloads_dir=root / "workspace" / "downloads",
        uploads_dir=root / "workspace" / "uploads",
        browser_profile_dir=root / "workspace" / "browser-profile",
        container_id=container_id,
        runtime=RuntimeEndpoint(host="127.0.0.1", cdp_port=9223, display=":99"),
        metadata={},
    )


def test_state_endpoints_require_auth() -> None:
    assert client.get("/sandbox/sb_missing/state").status_code == 401
    assert client.post("/sandbox/sb_missing/state", json={"state": {}}).status_code == 401


def test_state_endpoints_return_404_for_missing_sandbox() -> None:
    assert client.get("/sandbox/sb_definitely_missing/state", headers=AUTH_HEADERS).status_code == 404
    assert client.post("/sandbox/sb_definitely_missing/state", json={"state": {}}, headers=AUTH_HEADERS).status_code == 404


@pytest.mark.parametrize(
    ("status", "container_id"),
    [
        (SandboxStatus.STOPPED, None),
        (SandboxStatus.STARTING, "cid-starting"),
        (SandboxStatus.RUNNING, None),
    ],
)
def test_state_endpoints_return_409_when_not_running(status: SandboxStatus, container_id: str | None) -> None:
    sb = _make_sandbox(f"sb_conflict_{status.value}_{bool(container_id)}", status=status, container_id=container_id)
    registry.put(sb)
    try:
        assert client.get(f"/sandbox/{sb.id}/state", headers=AUTH_HEADERS).status_code == 409
        assert client.post(f"/sandbox/{sb.id}/state", json={"state": {}}, headers=AUTH_HEADERS).status_code == 409
    finally:
        registry.remove(sb.id)


def test_state_export_passes_include_local_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    sb = _make_sandbox("sb_export_ok")
    registry.put(sb)
    captured: list[bool] = []

    async def fake_export(sandbox, *, include_local_storage: bool = True) -> SessionState:
        assert sandbox.id == sb.id
        captured.append(include_local_storage)
        return SessionState(
            version=1,
            exported_at=datetime.now(timezone.utc),
            browser_engine="chromium",
            urls=["https://example.com/"],
            cookies=[CookieItem(name="sid", value="ok", domain=".example.com")],
            origins=[],
        )

    monkeypatch.setattr(state_service, "export_state", fake_export)
    try:
        res1 = client.get(f"/sandbox/{sb.id}/state", headers=AUTH_HEADERS)
        assert res1.status_code == 200
        assert res1.json()["code"] == 0
        assert res1.json()["data"]["version"] == 1

        res2 = client.get(f"/sandbox/{sb.id}/state?include_local_storage=false", headers=AUTH_HEADERS)
        assert res2.status_code == 200
        assert captured == [True, False]
    finally:
        registry.remove(sb.id)


def test_state_import_enforces_max_bytes_413(monkeypatch: pytest.MonkeyPatch) -> None:
    sb = _make_sandbox("sb_limit_413")
    registry.put(sb)
    settings = get_settings()
    monkeypatch.setattr(settings, "state_max_bytes", 128)
    try:
        oversized = json.dumps({"state": {"cookies": [{"name": "a", "value": "x" * 300, "domain": ".example.com"}]}})
        res = client.post(
            f"/sandbox/{sb.id}/state",
            content=oversized.encode("utf-8"),
            headers={**AUTH_HEADERS, "Content-Type": "application/json"},
        )
        assert res.status_code == 413
        assert "exceeds maximum size" in res.json()["message"]

        # Even if Content-Length is spoofed smaller or omitted, body stream limit catches it.
        res2 = client.post(
            f"/sandbox/{sb.id}/state",
            content=oversized.encode("utf-8"),
            headers={**AUTH_HEADERS, "Content-Type": "application/json", "Content-Length": "10"},
        )
        assert res2.status_code == 413
    finally:
        registry.remove(sb.id)


def test_state_import_never_leaks_sentinel_value_in_422_or_200_or_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sb = _make_sandbox("sb_redact_sentinel")
    registry.put(sb)
    caplog.set_level(logging.DEBUG)

    async def fake_import(sandbox, request):
        assert sandbox.id == sb.id
        return ImportStateResponse(
            mode=request.mode,
            cookies_imported=1,
            cookies_failed=0,
            origins_imported=1,
            origins_skipped=0,
            local_storage_items_imported=1,
            restored_url=request.restore_url,
            warnings=["failed to import cookie 'other' for domain '.example.com'"],
        )

    monkeypatch.setattr(state_service, "import_state", fake_import)
    try:
        # 422 on invalid sameSite with sentinel cookie value
        bad_res = client.post(
            f"/sandbox/{sb.id}/state",
            json={
                "state": {
                    "cookies": [
                        {"name": "auth", "value": SENTINEL, "domain": ".example.com", "sameSite": "InvalidMode"}
                    ],
                    "origins": [
                        {"origin": "https://example.com", "localStorage": [{"name": "tok", "value": SENTINEL}]}
                    ],
                }
            },
            headers=AUTH_HEADERS,
        )
        assert bad_res.status_code == 422
        assert SENTINEL not in bad_res.text

        # 422 on invalid JSON containing sentinel
        bad_json = client.post(
            f"/sandbox/{sb.id}/state",
            content=f'{{"broken": "{SENTINEL}"'.encode("utf-8"),
            headers={**AUTH_HEADERS, "Content-Type": "application/json"},
        )
        assert bad_json.status_code == 422
        assert SENTINEL not in bad_json.text

        # 200 success response must not contain sentinel
        ok_res = client.post(
            f"/sandbox/{sb.id}/state",
            json={
                "state": {
                    "cookies": [{"name": "auth", "value": SENTINEL, "domain": ".example.com"}],
                    "origins": [
                        {"origin": "https://example.com", "localStorage": [{"name": "tok", "value": SENTINEL}]}
                    ],
                },
                "mode": "replace",
                "restore_url": "https://example.com/home",
            },
            headers=AUTH_HEADERS,
        )
        assert ok_res.status_code == 200
        assert SENTINEL not in ok_res.text
        assert SENTINEL not in caplog.text
    finally:
        registry.remove(sb.id)


@pytest.mark.parametrize("action", ["state_export", "state_import"])
def test_browser_command_rejects_internal_state_actions(action: str) -> None:
    sb = _make_sandbox(f"sb_reject_{action}", engine=BrowserEngine.CAMOUFOX)
    registry.put(sb)
    try:
        res = client.post(
            f"/sandbox/{sb.id}/browser/command",
            json={"action": action},
            headers=AUTH_HEADERS,
        )
        assert res.status_code == 422
    finally:
        registry.remove(sb.id)


def test_state_unhandled_validation_error_does_not_leak_sentinel_to_logs_or_500_response(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sb = _make_sandbox("sb_500_redact")
    registry.put(sb)
    caplog.set_level(logging.DEBUG)

    async def boom_export(_sandbox, *, include_local_storage: bool = True):
        del include_local_storage
        # Trigger a real Pydantic ValidationError whose input_value contains SENTINEL
        CookieItem.model_validate({"name": "auth", "value": SENTINEL, "domain": ".example.com", "sameSite": "BAD"})

    monkeypatch.setattr(state_service, "export_state", boom_export)
    no_raise_client = TestClient(app, raise_server_exceptions=False)
    try:
        res = no_raise_client.get(f"/sandbox/{sb.id}/state", headers=AUTH_HEADERS)
        assert res.status_code == 500
        assert SENTINEL not in res.text
        assert SENTINEL not in caplog.text
    finally:
        registry.remove(sb.id)


def test_state_export_over_200_origins_succeeds_without_leaking_sentinel_in_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sb = _make_sandbox("sb_over200_origins", engine=BrowserEngine.CAMOUFOX)
    registry.put(sb)
    caplog.set_level(logging.DEBUG)

    def fake_control(_container_id: str, _command: dict, timeout: int = 35) -> dict:
        del timeout
        return {
            "cookies": [{"name": "sid", "value": SENTINEL, "domain": ".example.com"}],
            "origins": [
                {"origin": f"https://o{i}.example.com", "localStorage": [{"name": "tok", "value": SENTINEL}]}
                for i in range(215)
            ],
            "urls": [f"https://o{i}.example.com/" for i in range(215)],
        }

    monkeypatch.setattr("app.services.state.docker_adapter.camoufox_control", fake_control)
    try:
        res = client.get(f"/sandbox/{sb.id}/state", headers=AUTH_HEADERS)
        assert res.status_code == 200
        data = res.json()["data"]
        assert len(data["origins"]) == 200
        assert len(data["urls"]) == 200
        assert SENTINEL not in caplog.text
    finally:
        registry.remove(sb.id)
