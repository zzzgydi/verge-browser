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
