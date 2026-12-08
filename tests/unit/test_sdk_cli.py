from __future__ import annotations

import json

import httpx
import pytest

from verge_browser import VergeClient, VergeConfigError, VergeConflictError
from verge_browser_cli import main


def test_sdk_reads_token_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERGE_BROWSER_TOKEN", "env-token")

    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["authorization"] = request.headers["Authorization"]
        return httpx.Response(200, json={"code": 0, "message": "ok", "data": []})

    client = VergeClient(http_client=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test"))
    try:
        assert client.list_sandboxes() == []
    finally:
        client.close()

    assert captured["authorization"] == "Bearer env-token"


def test_sdk_maps_http_errors() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"code": 409, "message": "alias already exists", "data": None})

    client = VergeClient(token="token", http_client=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test"))
    try:
        with pytest.raises(VergeConflictError, match="alias already exists"):
            client.create_sandbox(alias="dup")
    finally:
        client.close()


def test_sdk_requires_token() -> None:
    with pytest.raises(VergeConfigError, match="missing token"):
        VergeClient(base_url="http://test", token=None)


def test_cli_json_output(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERGE_BROWSER_TOKEN", "token")
    original_client = httpx.Client

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "message": "ok", "data": [{"id": "sb_123", "alias": "demo"}]})

    monkeypatch.setattr(
        "verge_browser.client.httpx.Client",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handler), base_url="http://test", headers=kwargs.get("headers")),
    )

    exit_code = main(["--base-url", "http://test", "--json", "sandbox", "list"])
    output = capsys.readouterr().out

    assert exit_code == 0
    assert json.loads(output) == [{"id": "sb_123", "alias": "demo"}]


def test_cli_plain_text_output_without_json(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERGE_BROWSER_TOKEN", "token")
    original_client = httpx.Client

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "message": "ok", "data": [{"id": "sb_123", "alias": "demo"}]})

    monkeypatch.setattr(
        "verge_browser.client.httpx.Client",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handler), base_url="http://test", headers=kwargs.get("headers")),
    )

    exit_code = main(["--base-url", "http://test", "sandbox", "list"])
    output = capsys.readouterr().out

    assert exit_code == 0
    assert output == "-   id: sb_123\n    alias: demo\n"


def test_cli_error_exit_code(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERGE_BROWSER_TOKEN", "token")
    original_client = httpx.Client

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": 401, "message": "invalid token", "data": None})

    monkeypatch.setattr(
        "verge_browser.client.httpx.Client",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handler), base_url="http://test", headers=kwargs.get("headers")),
    )

    exit_code = main(["--base-url", "http://test", "--json", "sandbox", "list"])
    error = json.loads(capsys.readouterr().err)

    assert exit_code == 3
    assert error["error"] == "invalid token"


def test_sdk_get_session_url_uses_canonical_sandbox_id_for_ticket() -> None:
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/sandbox/demo":
            return httpx.Response(
                200,
                json={"code": 0, "message": "ok", "data": {"id": "sb_123", "alias": "demo", "kind": "xvfb_vnc", "browser": {}}},
            )
        if request.url.path == "/sandbox/sb_123/session/apply":
            return httpx.Response(
                200,
                json={"code": 0, "message": "ok", "data": {"ticket": "ticket-1", "session_url": "http://test/sandbox/sb_123/session/?ticket=ticket-1", "mode": "one_time", "ttl_sec": 60, "expires_at": None}},
            )
        raise AssertionError(f"unexpected path: {request.url.path}")

    client = VergeClient(token="token", http_client=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test"))
    try:
        payload = client.get_session_url("demo")
    finally:
        client.close()

    assert payload["url"] == "http://test/sandbox/sb_123/session/?ticket=ticket-1"
    assert seen_paths == ["/sandbox/demo", "/sandbox/sb_123/session/apply"]


def test_sdk_create_sandbox_sends_kind() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["json"] = json.loads(request.content.decode())
        return httpx.Response(201, json={"code": 0, "message": "sandbox created", "data": {"id": "sb_1", "kind": "xpra"}})

    client = VergeClient(token="token", http_client=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test"))
    try:
        client.create_sandbox(kind="xpra")
    finally:
        client.close()

    assert captured["json"] == {"kind": "xpra", "browser_engine": "chromium", "width": 1440, "height": 900, "enable_gpu": False, "metadata": {}}


def test_sdk_and_cli_forward_timezone_and_locale(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from verge_browser_cli import build_parser

    parsed = build_parser().parse_args(
        ["sandbox", "create", "--timezone", "America/New_York", "--locale", "en-US"]
    )
    assert parsed.width == 1440
    assert parsed.height == 900
    assert parsed.timezone == "America/New_York"
    assert parsed.locale == "en-US"

    monkeypatch.setenv("VERGE_BROWSER_TOKEN", "token")
    original_client = httpx.Client
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode()))
        return httpx.Response(201, json={"code": 0, "message": "ok", "data": {"id": "sb_tz"}})

    monkeypatch.setattr(
        "verge_browser.client.httpx.Client",
        lambda **kw: original_client(
            transport=httpx.MockTransport(handler), base_url="http://test", headers=kw.get("headers")
        ),
    )

    assert main(["sandbox", "create", "--timezone", "Asia/Shanghai", "--locale", "zh-CN", "--json"]) == 0
    assert captured["timezone"] == "Asia/Shanghai"
    assert captured["locale"] == "zh-CN"
    assert captured["width"] == 1440
    assert captured["height"] == 900
    assert json.loads(capsys.readouterr().out) == {"id": "sb_tz"}


def test_sdk_and_cli_select_cloak_engine() -> None:
    from verge_browser_cli import build_parser
    parsed = build_parser().parse_args(["sandbox", "create", "--browser-engine", "cloakbrowser"])
    assert parsed.browser_engine == "cloakbrowser"
    captured = {}
    def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(201, json={"code": 0, "message": "ok", "data": {"id": "sb_1"}})
    client = VergeClient(token="test", http_client=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test"))
    client.create_sandbox(browser_engine="cloakbrowser")
    assert captured["browser_engine"] == "cloakbrowser"


def test_camoufox_cli_keeps_tab_and_empty_text(monkeypatch, capsys):
    monkeypatch.setenv("VERGE_BROWSER_TOKEN", "token")
    original_client = httpx.Client
    calls = []
    def handler(request):
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"code": 0, "message": "ok", "data": {}})
    monkeypatch.setattr("verge_browser.client.httpx.Client", lambda **kw: original_client(
        transport=httpx.MockTransport(handler), base_url="http://test", headers=kw.get("headers")))
    assert main(["browser", "fill", "fox", "@e2", "", "--tab", "research", "--json"]) == 0
    assert calls == [("/sandbox/fox/browser/command", {"action": "fill", "ref": "@e2", "text": "", "tab": "research"})]
    assert json.loads(capsys.readouterr().out) == {}


def test_python_cdp_ticket_options_match_skill(monkeypatch, capsys):
    monkeypatch.setenv('VERGE_BROWSER_TOKEN', 'token')
    original_client = httpx.Client
    calls = []
    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={'code':0, 'message':'ok', 'data':{'cdp_url':'ws://test'}})
    monkeypatch.setattr('verge_browser.client.httpx.Client', lambda **kw: original_client(
        transport=httpx.MockTransport(handler), base_url='http://test', headers=kw.get('headers')))
    assert main(['sandbox','cdp','demo','--mode','reusable','--ttl-sec','300','--json']) == 0
    assert calls == [{'mode':'reusable','ttl_sec':300}]
    assert json.loads(capsys.readouterr().out)['cdp_url'] == 'ws://test'


def test_sdk_and_cli_select_fingerprint_chromium_engine() -> None:
    from verge_browser_cli import build_parser

    parsed = build_parser().parse_args(
        ["sandbox", "create", "--browser-engine", "fingerprint-chromium", "--fingerprint-seed", "424242"]
    )
    assert parsed.browser_engine == "fingerprint-chromium"
    assert parsed.fingerprint_seed == 424242

    captured = {}

    def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(201, json={"code": 0, "message": "ok", "data": {"id": "sb_fp"}})

    client = VergeClient(token="test", http_client=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test"))
    try:
        client.create_sandbox(browser_engine="fingerprint-chromium", fingerprint_seed=424242)
    finally:
        client.close()
    assert captured["browser_engine"] == "fingerprint-chromium"
    assert captured["fingerprint_seed"] == 424242


def test_python_sdk_state_methods_and_413() -> None:
    from verge_browser import VergeConflictError, VergeValidationError

    requests_seen: list[tuple[str, str, dict | None]] = []
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        body = json.loads(request.content) if request.content else None
        requests_seen.append((request.method, str(request.url), body))
        if request.method == "GET" and request.url.path == "/sandbox/sb_1/state":
            return httpx.Response(200, json={"code": 0, "message": "ok", "data": {"version": 1, "cookies": [], "origins": []}})
        if request.method == "POST" and request.url.path == "/sandbox/sb_1/state":
            return httpx.Response(
                200,
                json={"code": 0, "message": "ok", "data": {"mode": "replace", "cookies_imported": 1, "cookies_failed": 0, "origins_imported": 0, "origins_skipped": 0, "local_storage_items_imported": 0, "restored_url": "https://example.com", "warnings": []}},
            )
        if request.method == "POST" and request.url.path == "/sandbox/sb_big/state":
            return httpx.Response(413, json={"code": 413, "message": "payload too large", "data": None})
        if request.method == "GET" and request.url.path == "/sandbox/sb_boot":
            poll_count += 1
            status = "STARTING" if poll_count == 1 else "RUNNING"
            return httpx.Response(200, json={"code": 0, "message": "ok", "data": {"id": "sb_boot", "status": status}})
        if request.method == "GET" and request.url.path == "/sandbox/sb_fail":
            return httpx.Response(200, json={"code": 0, "message": "ok", "data": {"id": "sb_fail", "status": "FAILED"}})
        return httpx.Response(404, json={"code": 404, "message": "not found", "data": None})

    client = VergeClient(token="test", http_client=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test"))
    try:
        exported = client.export_state("sb_1", include_local_storage=False)
        assert exported["version"] == 1
        assert "include_local_storage=false" in requests_seen[-1][1]

        imported = client.import_state("sb_1", exported, mode="replace", restore_url="https://example.com", inject_local_storage=False)
        assert imported["cookies_imported"] == 1
        assert requests_seen[-1][2] == {
            "state": exported,
            "mode": "replace",
            "inject_local_storage": False,
            "restore_url": "https://example.com",
        }

        with pytest.raises(VergeValidationError):
            client.import_state("sb_big", {"cookies": []})

        ready = client.wait_for_sandbox_ready("sb_boot", timeout_sec=5, poll_interval_sec=0.01)
        assert ready["status"] == "RUNNING"
        assert poll_count == 2

        with pytest.raises(VergeConflictError):
            client.wait_for_sandbox_ready("sb_fail", timeout_sec=5, poll_interval_sec=0.01)
    finally:
        client.close()


def test_python_cli_state_export_0600_and_stdout_redaction(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import os
    from verge_browser_cli import main

    monkeypatch.setenv("VERGE_BROWSER_TOKEN", "dev-admin-token")
    secret_val = "CLI_EXPORT_SECRET_888"
    original_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/sandbox/demo/state":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "message": "ok",
                    "data": {
                        "version": 1,
                        "browser_engine": "chromium",
                        "urls": ["https://example.com/"],
                        "cookies": [{"name": "sid", "value": secret_val, "domain": ".example.com"}],
                        "origins": [],
                    },
                },
            )
        return httpx.Response(404, json={"code": 404, "message": "not found", "data": None})

    monkeypatch.setattr(
        "verge_browser.client.httpx.Client",
        lambda **kw: original_client(transport=httpx.MockTransport(handler), base_url="http://test", headers=kw.get("headers")),
    )

    out_file = tmp_path / "state.json"
    # Pre-create with 0644 permissions to verify atomic 0600 replacement
    out_file.write_text("old-content", encoding="utf-8")
    os.chmod(out_file, 0o644)
    assert main(["state", "export", "demo", "--output", str(out_file), "--json"]) == 0
    stdout = capsys.readouterr().out
    assert secret_val not in stdout
    summary = json.loads(stdout)
    assert summary["cookies"] == 1
    assert (os.stat(out_file).st_mode & 0o777) == 0o600
    assert json.loads(out_file.read_text(encoding="utf-8"))["cookies"][0]["value"] == secret_val
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]

    # Without --output, emits JSON directly to stdout
    assert main(["state", "export", "demo"]) == 0
    raw_out = capsys.readouterr().out
    assert json.loads(raw_out)["cookies"][0]["value"] == secret_val


def test_python_cli_sandbox_create_with_state_file_orchestration(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from verge_browser_cli import EXIT_CONFIG, main

    monkeypatch.setenv("VERGE_BROWSER_TOKEN", "dev-admin-token")
    original_client = httpx.Client
    calls: list[tuple[str, str]] = []
    poll = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll
        calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/sandbox":
            return httpx.Response(201, json={"code": 0, "message": "ok", "data": {"id": "sb_new", "status": "STARTING"}})
        if request.method == "GET" and request.url.path == "/sandbox/sb_new":
            poll += 1
            return httpx.Response(200, json={"code": 0, "message": "ok", "data": {"id": "sb_new", "status": "RUNNING"}})
        if request.method == "POST" and request.url.path == "/sandbox/sb_new/state":
            body = json.loads(request.content)
            assert body["mode"] == "replace"
            assert body["restore_url"] == "https://example.com"
            return httpx.Response(
                200,
                json={"code": 0, "message": "ok", "data": {"mode": "replace", "cookies_imported": 1, "cookies_failed": 0, "origins_imported": 0, "origins_skipped": 0, "local_storage_items_imported": 0, "restored_url": "https://example.com", "warnings": []}},
            )
        return httpx.Response(404, json={"code": 404, "message": "not found", "data": None})

    monkeypatch.setattr(
        "verge_browser.client.httpx.Client",
        lambda **kw: original_client(transport=httpx.MockTransport(handler), base_url="http://test", headers=kw.get("headers")),
    )

    # Bad JSON file fails locally with EXIT_CONFIG=2 and sends zero HTTP requests
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not-json", encoding="utf-8")
    assert main(["sandbox", "create", "--state-file", str(bad_file), "--json"]) == EXIT_CONFIG
    assert calls == []
    capsys.readouterr()

    # Invalid nested cookie/origin fails locally with EXIT_CONFIG=2 and sends zero HTTP requests
    bad_cookie_file = tmp_path / "bad-cookie.json"
    bad_cookie_file.write_text(json.dumps({"cookies": [{"value": "x"}]}), encoding="utf-8")
    assert main(["sandbox", "create", "--state-file", str(bad_cookie_file), "--json"]) == EXIT_CONFIG
    assert calls == []
    capsys.readouterr()

    bad_origin_file = tmp_path / "bad-origin.json"
    bad_origin_file.write_text(json.dumps({"origins": [{"origin": "javascript:alert(1)"}]}), encoding="utf-8")
    assert main(["sandbox", "create", "--state-file", str(bad_origin_file), "--json"]) == EXIT_CONFIG
    assert calls == []
    capsys.readouterr()

    # Valid state file: create -> wait_for_sandbox_ready -> import_state
    good_file = tmp_path / "good.json"
    good_file.write_text(json.dumps({"version": 1, "cookies": [{"name": "sid", "value": "v", "domain": ".example.com"}]}), encoding="utf-8")
    assert (
        main(
            [
                "sandbox",
                "create",
                "--browser-engine",
                "camoufox",
                "--state-file",
                str(good_file),
                "--state-mode",
                "replace",
                "--restore-url",
                "https://example.com",
                "--json",
            ]
        )
        == 0
    )
    assert calls == [("POST", "/sandbox"), ("GET", "/sandbox/sb_new"), ("POST", "/sandbox/sb_new/state")]
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "RUNNING"
    assert out["state_import"]["cookies_imported"] == 1


def test_python_cli_sandbox_create_state_import_error_includes_sandbox_id(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from verge_browser_cli import EXIT_VALIDATION, main

    monkeypatch.setenv("VERGE_BROWSER_TOKEN", "dev-admin-token")
    original_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/sandbox":
            return httpx.Response(201, json={"code": 0, "message": "ok", "data": {"id": "sb_created_42", "status": "RUNNING"}})
        if request.method == "POST" and request.url.path == "/sandbox/sb_created_42/state":
            return httpx.Response(422, json={"code": 422, "message": "state.cookies: invalid", "data": None})
        return httpx.Response(404, json={"code": 404, "message": "not found", "data": None})

    monkeypatch.setattr(
        "verge_browser.client.httpx.Client",
        lambda **kw: original_client(transport=httpx.MockTransport(handler), base_url="http://test", headers=kw.get("headers")),
    )

    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"version": 1, "cookies": [{"name": "sid", "value": "v", "domain": ".example.com"}]}), encoding="utf-8")
    code = main(["sandbox", "create", "--state-file", str(state_file), "--json"])
    assert code == EXIT_VALIDATION
    err = json.loads(capsys.readouterr().err)["error"]
    assert "sb_created_42" in err

