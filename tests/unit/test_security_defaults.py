from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.main import create_app
from app.models.sandbox import RuntimeEndpoint, SandboxKind, SandboxRecord, SandboxStatus
from app.services.registry import registry

AUTH = {"Authorization": "Bearer dev-admin-token"}


def _seed_sandbox(tmp_path: Path, sandbox_id: str = "sb_sec") -> SandboxRecord:
    root = tmp_path / sandbox_id
    workspace = root / "workspace"
    sandbox = SandboxRecord(
        id=sandbox_id,
        kind=SandboxKind.XVFB_VNC,
        status=SandboxStatus.RUNNING,
        workspace_dir=workspace,
        downloads_dir=workspace / "downloads",
        uploads_dir=workspace / "uploads",
        browser_profile_dir=workspace / "browser-profile",
        container_id="cid-sec",
        runtime=RuntimeEndpoint(host="127.0.0.1", cdp_port=9223, session_port=6080, display=":100"),
    )
    registry.put(sandbox)
    return sandbox


def test_docker_compose_defaults_to_loopback_and_trusted_proxy_default() -> None:
    compose = Path("deployments/docker-compose.yml").read_text(encoding="utf-8")
    assert "${VERGE_API_BIND_HOST:-127.0.0.1}:${VERGE_API_PORT:-8000}:8000" in compose
    assert "FORWARDED_ALLOW_IPS: ${FORWARDED_ALLOW_IPS:-127.0.0.1}" in compose


def test_session_cookie_secure_flag_matches_request_scheme(tmp_path: Path) -> None:
    sandbox = _seed_sandbox(tmp_path, "sb_cookie")
    try:
        app = create_app()
        http_client = TestClient(app, base_url="http://testserver")
        ticket = http_client.post(f"/sandbox/{sandbox.id}/session/apply", headers=AUTH).json()["data"]["ticket"]
        resp = http_client.get(
            f"/sandbox/{sandbox.id}/session/",
            params={"ticket": ticket},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        set_cookie = resp.headers["set-cookie"]
        assert "sandbox_session=" in set_cookie
        assert "httponly" in set_cookie.lower()
        assert "secure" not in set_cookie.lower()

        https_client = TestClient(app, base_url="https://testserver")
        ticket = https_client.post(f"/sandbox/{sandbox.id}/session/apply", headers=AUTH).json()["data"]["ticket"]
        resp = https_client.get(
            f"/sandbox/{sandbox.id}/session/",
            params={"ticket": ticket},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        set_cookie = resp.headers["set-cookie"]
        assert "sandbox_session=" in set_cookie
        assert "httponly" in set_cookie.lower()
        assert "secure" in set_cookie.lower()
    finally:
        registry.remove(sandbox.id)


def test_trusted_vs_untrusted_proxy_headers_for_urls_and_cookies(tmp_path: Path) -> None:
    sandbox = _seed_sandbox(tmp_path, "sb_proxy")
    try:
        # TestClient uses client=("testclient", 50000); trust "testclient" to simulate a trusted proxy,
        # and trust only "127.0.0.1" to simulate an untrusted proxy peer.
        trusted_app = ProxyHeadersMiddleware(create_app(), trusted_hosts=["testclient"])
        untrusted_app = ProxyHeadersMiddleware(create_app(), trusted_hosts=["127.0.0.1"])

        forwarded_headers = {**AUTH, "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.10"}

        trusted_client = TestClient(trusted_app, base_url="http://example.com")
        session_resp = trusted_client.post(f"/sandbox/{sandbox.id}/session/apply", headers=forwarded_headers)
        assert session_resp.status_code == 200
        session_data = session_resp.json()["data"]
        assert session_data["session_url"].startswith("https://example.com/")

        cdp_resp = trusted_client.post(f"/sandbox/{sandbox.id}/cdp/apply", headers=forwarded_headers)
        assert cdp_resp.status_code == 200
        assert cdp_resp.json()["data"]["cdp_url"].startswith("wss://example.com/")

        entry = trusted_client.get(
            f"/sandbox/{sandbox.id}/session/",
            params={"ticket": session_data["ticket"]},
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.10"},
            follow_redirects=False,
        )
        assert entry.status_code == 302
        assert "secure" in entry.headers["set-cookie"].lower()

        untrusted_client = TestClient(untrusted_app, base_url="http://example.com")
        session_resp = untrusted_client.post(f"/sandbox/{sandbox.id}/session/apply", headers=forwarded_headers)
        assert session_resp.status_code == 200
        session_data = session_resp.json()["data"]
        assert session_data["session_url"].startswith("http://example.com/")

        cdp_resp = untrusted_client.post(f"/sandbox/{sandbox.id}/cdp/apply", headers=forwarded_headers)
        assert cdp_resp.status_code == 200
        assert cdp_resp.json()["data"]["cdp_url"].startswith("ws://example.com/")

        entry = untrusted_client.get(
            f"/sandbox/{sandbox.id}/session/",
            params={"ticket": session_data["ticket"]},
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.10"},
            follow_redirects=False,
        )
        assert entry.status_code == 302
        assert "secure" not in entry.headers["set-cookie"].lower()
    finally:
        registry.remove(sandbox.id)


def test_bearer_token_validation_returns_401() -> None:
    client = TestClient(create_app())
    assert client.get("/sandbox").status_code == 401
    assert client.get("/sandbox", headers={"Authorization": "Basic abc"}).status_code == 401
    assert client.get("/sandbox", headers={"Authorization": "Bearer wrong-token"}).status_code == 401
    assert client.get("/sandbox", headers=AUTH).status_code == 200


def test_unhandled_exception_returns_sanitized_500_envelope_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    app = create_app()

    @app.get("/_test_boom")
    async def boom() -> None:
        raise RuntimeError("secret-db-password-leaked")

    client = TestClient(app, raise_server_exceptions=False)
    with caplog.at_level("ERROR", logger="app.main"):
        resp = client.get("/_test_boom")

    assert resp.status_code == 500
    assert resp.json() == {"code": 500, "message": "internal server error", "data": None}
    assert "secret-db-password-leaked" not in resp.text
    assert "secret-db-password-leaked" in caplog.text
