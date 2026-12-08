from __future__ import annotations

import asyncio
import csv
import importlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import _check_container_health, _check_container_health_async, _reconcile_runtime_state, app
from app.models.sandbox import BrowserEngine, SandboxKind, SandboxRecord, SandboxStatus
from app.schemas.sandbox import CreateSandboxRequest
from app.services.browser import browser_service
from app.services.docker_adapter import DockerAdapter, ManagedContainer, docker_adapter
from app.services.engines import fingerprint_chromium_unavailable_reason
from app.services.registry import SandboxRegistry, registry

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("VERGE_SANDBOX_BASE_DIR", str(tmp_path / "sandboxes"))
    monkeypatch.setenv("VERGE_FINGERPRINT_CHROMIUM_ENABLED", "false")
    monkeypatch.delenv("VERGE_FINGERPRINT_CHROMIUM_BINARY_DIR", raising=False)
    monkeypatch.delenv("VERGE_FINGERPRINT_CHROMIUM_BINARY", raising=False)
    monkeypatch.setattr(docker_adapter, "is_available", lambda: True)
    monkeypatch.setattr(docker_adapter, "image_exists", lambda _: True)
    monkeypatch.setattr(docker_adapter, "fingerprint_chromium_image_supported", lambda _: True)
    monkeypatch.setattr("app.services.docker_adapter.platform.system", lambda: "Linux")
    monkeypatch.setattr("app.services.docker_adapter.platform.machine", lambda: "x86_64")
    for sandbox in tuple(registry.all()):
        registry.delete(sandbox.id)
    yield
    for sandbox in tuple(registry.all()):
        registry.delete(sandbox.id)
    get_settings.cache_clear()


@pytest.fixture
def runtime_module(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_ROOT / "apps/runtime-common"))
    return importlib.import_module("fingerprint_chromium_runtime")


@pytest.fixture
def configured_fp(tmp_path):
    binary_dir = tmp_path / "fp-chromium"
    binary_dir.mkdir()
    binary = binary_dir / "chrome"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    settings = get_settings()
    settings.fingerprint_chromium_enabled = True
    settings.fingerprint_chromium_binary_dir = binary_dir
    settings.fingerprint_chromium_binary = "chrome"
    return settings, binary_dir, binary


def test_engine_discovery_reports_unconfigured_and_configured(configured_fp, monkeypatch):
    settings, _, binary = configured_fp
    client = TestClient(app)
    headers = {"Authorization": "Bearer dev-admin-token"}

    resp = client.get("/runtime/engines", headers=headers)
    assert resp.status_code == 200
    items = {item["browser_engine"]: item for item in resp.json()["data"]}
    fp = items["fingerprint-chromium"]
    assert fp["available"] is True
    assert fp["reason"] is None
    assert fp["automation"] == "cdp"
    assert fp["kinds"] == [SandboxKind.XVFB_VNC.value, SandboxKind.XPRA.value]

    # Non-executable binary marks engine unavailable
    binary.chmod(0o644)
    reason = fingerprint_chromium_unavailable_reason()
    assert reason is not None
    assert "x86_64" in reason

    # Disabled setting marks engine unavailable with x86_64 hint
    binary.chmod(0o755)
    settings.fingerprint_chromium_enabled = False
    resp_off = client.get("/runtime/engines", headers=headers)
    fp_off = {item["browser_engine"]: item for item in resp_off.json()["data"]}["fingerprint-chromium"]
    assert fp_off["available"] is False
    assert "x86_64" in (fp_off["reason"] or "")
    assert fp_off["kinds"] == []
    assert fp_off["automation"] == "cdp"

    # Missing or unsupported runtime image marks engine unavailable
    settings.fingerprint_chromium_enabled = True
    monkeypatch.setattr(docker_adapter, "fingerprint_chromium_image_supported", lambda _: False)
    assert "missing" in (fingerprint_chromium_unavailable_reason() or "")


@pytest.mark.parametrize(
    "system,machine,expected_allowed",
    [
        ("Linux", "aarch64", False),
        ("Darwin", "arm64", True),
        ("Linux", "x86_64", True),
        ("Linux", "amd64", True),
    ],
)
def test_host_arch_consistency_between_discovery_and_create(
    configured_fp, tmp_path, monkeypatch, system, machine, expected_allowed
):
    monkeypatch.setattr("app.services.docker_adapter.platform.system", lambda: system)
    monkeypatch.setattr("app.services.docker_adapter.platform.machine", lambda: machine)

    reason = fingerprint_chromium_unavailable_reason()
    adapter = DockerAdapter()
    monkeypatch.setattr(adapter, "image_exists", lambda _: True)

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="cid-arch\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout='[{"NetworkSettings":{"Networks":{"bridge":{"IPAddress":"172.18.0.10"}}}}]', stderr="",
            )
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr("app.services.docker_adapter.subprocess.run", fake_run)
    workspace = tmp_path / "sb_arch/workspace"
    workspace.mkdir(parents=True)
    result = adapter.create_container(
        sandbox_id="sb_arch",
        kind=SandboxKind.XVFB_VNC,
        browser_engine=BrowserEngine.FINGERPRINT_CHROMIUM,
        workspace_dir=workspace,
        width=1280,
        height=720,
        default_url=None,
        image=None,
    )

    if expected_allowed:
        assert reason is None
        assert result.container_id == "cid-arch"
        assert result.error is None
    else:
        assert reason is not None and "x86_64" in reason
        assert result.container_id is None
        assert result.error == reason


@pytest.mark.parametrize(
    "stdout,returncode,expected",
    [
        (
            '{"os":"linux","architecture":"amd64","labels":{"io.verge.browser.engines":"chromium fingerprint-chromium","io.verge.browser.launcher-version":"1"}}',
            0,
            True,
        ),
        (
            '{"os":"linux","architecture":"arm64","labels":{"io.verge.browser.engines":"chromium fingerprint-chromium","io.verge.browser.launcher-version":"1"}}',
            0,
            False,
        ),
        (
            '{"os":"linux","architecture":"amd64","labels":{"io.verge.browser.engines":"chromium","io.verge.browser.launcher-version":"1"}}',
            0,
            False,
        ),
        (
            '{"os":"linux","architecture":"amd64","labels":{"io.verge.browser.engines":"chromium fingerprint-chromium"}}',
            0,
            False,
        ),
        ("", 1, False),
    ],
)
def test_fingerprint_chromium_image_supported_inspects_platform_and_labels(monkeypatch, stdout, returncode, expected):
    adapter = DockerAdapter()
    monkeypatch.setattr(
        "app.services.docker_adapter.subprocess.run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=""),
    )
    assert adapter.fingerprint_chromium_image_supported("verge-browser-runtime-xvfb:latest") is expected


def test_runtime_dockerfiles_declare_fingerprint_chromium_engine_label():
    for dockerfile in ("docker/runtime-xvfb.Dockerfile", "docker/runtime-xpra.Dockerfile"):
        content = (REPO_ROOT / dockerfile).read_text(encoding="utf-8")
        assert 'io.verge.browser.engines="chromium fingerprint-chromium"' in content
        assert 'io.verge.browser.launcher-version="1"' in content


def test_deterministic_seed_derivation_and_validation(runtime_module):
    seed_a1 = runtime_module.derive_fingerprint_seed("sb_abc123")
    seed_a2 = runtime_module.derive_fingerprint_seed("sb_abc123")
    seed_b = runtime_module.derive_fingerprint_seed("sb_xyz789")
    assert seed_a1 == seed_a2
    assert seed_a1 != seed_b
    assert 1 <= seed_a1 <= 2_147_483_647
    assert 1 <= seed_b <= 2_147_483_647

    assert runtime_module.resolve_seed({"SANDBOX_ID": "sb_abc123"}) == seed_a1
    assert runtime_module.resolve_seed({"SANDBOX_ID": "sb_abc123", "FINGERPRINT_SEED": "987654"}) == 987654
    assert runtime_module.resolve_seed({"SANDBOX_ID": "sb_abc123", "FINGERPRINT_SEED": "  42  "}) == 42

    for bad in ("", "   ", "0", "-5", "abc", "2147483648", "12.34", "0x10", "1e3", "²", "١٢٣"):
        with pytest.raises(runtime_module.RuntimeFailure) as exc:
            runtime_module.resolve_seed({"SANDBOX_ID": "sb_abc123", "FINGERPRINT_SEED": bad})
        assert exc.value.code == "INVALID_SEED"


@pytest.mark.parametrize("raw_seed,expected", [(12345, 12345), ("67890", 67890), (" 42 ", 42), (2_147_483_647, 2_147_483_647)])
def test_schema_accepts_valid_fingerprint_seed(raw_seed, expected):
    req = CreateSandboxRequest(browser_engine=BrowserEngine.FINGERPRINT_CHROMIUM, fingerprint_seed=raw_seed)
    assert req.fingerprint_seed == expected


@pytest.mark.parametrize("bad_seed", [0, -1, 2_147_483_648, "0", "-10", "not-a-number", "", True])
def test_schema_rejects_invalid_fingerprint_seed(bad_seed):
    with pytest.raises(ValueError):
        CreateSandboxRequest(browser_engine=BrowserEngine.FINGERPRINT_CHROMIUM, fingerprint_seed=bad_seed)


def test_schema_rejects_fingerprint_seed_for_other_engines():
    with pytest.raises(ValueError, match="fingerprint-chromium"):
        CreateSandboxRequest(browser_engine=BrowserEngine.CHROMIUM, fingerprint_seed=12345)


@pytest.mark.parametrize("kind", list(SandboxKind))
def test_docker_adapter_mounts_binary_and_passes_env(configured_fp, tmp_path, monkeypatch, kind):
    _, binary_dir, _ = configured_fp
    adapter = DockerAdapter()
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if cmd[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="cid-fp\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout='[{"NetworkSettings":{"Networks":{"bridge":{"IPAddress":"172.18.0.9"}}}}]', stderr="",
            )
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr("app.services.docker_adapter.subprocess.run", fake_run)
    monkeypatch.setattr("app.services.docker_adapter.platform.system", lambda: "Linux")
    monkeypatch.setattr("app.services.docker_adapter.platform.machine", lambda: "x86_64")

    workspace = tmp_path / "sb_fp/workspace"
    workspace.mkdir(parents=True)
    result = adapter.create_container(
        sandbox_id="sb_fp",
        kind=kind,
        browser_engine=BrowserEngine.FINGERPRINT_CHROMIUM,
        fingerprint_seed=777888,
        workspace_dir=workspace,
        width=1440,
        height=900,
        default_url="https://example.com",
        image=None,
        locale="en-US",
        timezone="America/New_York",
        http_proxy="http://proxy.local:8080",
    )
    assert result.container_id == "cid-fp"
    assert result.error is None

    docker_run = calls[1]
    assert "--platform" in docker_run
    assert docker_run[docker_run.index("--platform") + 1] == "linux/amd64"
    assert "verge.browser.engine=fingerprint-chromium" in docker_run
    assert "BROWSER_ENGINE=fingerprint-chromium" in docker_run
    assert f"type=bind,src={binary_dir},dst=/opt/verge/fingerprint-chromium,readonly" in docker_run
    assert "FINGERPRINT_CHROMIUM_BIN=/opt/verge/fingerprint-chromium/chrome" in docker_run
    assert "FINGERPRINT_BRAND=Chrome" in docker_run
    assert "FINGERPRINT_SEED=777888" in docker_run
    assert "BROWSER_LOCALE=en-US" in docker_run
    assert "TZ=America/New_York" in docker_run
    assert "HTTP_PROXY=http://proxy.local:8080" in docker_run
    assert docker_run[-1] == get_settings().runtime_image_for_kind(kind)


def test_docker_adapter_rejects_non_amd64_linux_and_unconfigured_binary(configured_fp, tmp_path, monkeypatch):
    settings, _, binary = configured_fp
    adapter = DockerAdapter()
    workspace = tmp_path / "sb_fp/workspace"
    workspace.mkdir(parents=True)

    # Non-amd64 Linux host error
    monkeypatch.setattr("app.services.docker_adapter.platform.system", lambda: "Linux")
    monkeypatch.setattr("app.services.docker_adapter.platform.machine", lambda: "aarch64")
    res_arch = adapter.create_container(
        sandbox_id="sb_fp",
        kind=SandboxKind.XVFB_VNC,
        browser_engine=BrowserEngine.FINGERPRINT_CHROMIUM,
        workspace_dir=workspace,
        width=1280,
        height=720,
        default_url=None,
        image=None,
    )
    assert res_arch.container_id is None
    assert "x86_64" in (res_arch.error or "")

    # Unconfigured binary dir error
    monkeypatch.setattr("app.services.docker_adapter.platform.machine", lambda: "x86_64")
    settings.fingerprint_chromium_binary_dir = None
    res_unconf = adapter.create_container(
        sandbox_id="sb_fp",
        kind=SandboxKind.XVFB_VNC,
        browser_engine=BrowserEngine.FINGERPRINT_CHROMIUM,
        workspace_dir=workspace,
        width=1280,
        height=720,
        default_url=None,
        image=None,
    )
    assert res_unconf.container_id is None
    assert "VERGE_FINGERPRINT_CHROMIUM_BINARY_DIR" in (res_unconf.error or "")

    # Missing executable file error
    settings.fingerprint_chromium_binary_dir = binary.parent
    binary.unlink()
    res_missing = adapter.create_container(
        sandbox_id="sb_fp",
        kind=SandboxKind.XVFB_VNC,
        browser_engine=BrowserEngine.FINGERPRINT_CHROMIUM,
        workspace_dir=workspace,
        width=1280,
        height=720,
        default_url=None,
        image=None,
    )
    assert res_missing.container_id is None
    assert "missing or not executable" in (res_missing.error or "")


def test_registry_persists_fingerprint_seed(tmp_path):
    base = tmp_path / "sandboxes"
    workspace = base / "sb_fp1/workspace"
    workspace.mkdir(parents=True)
    reg = SandboxRegistry()
    from app.models.sandbox import SandboxRecord, SandboxStatus

    rec = SandboxRecord(
        id="sb_fp1",
        kind=SandboxKind.XVFB_VNC,
        browser_engine=BrowserEngine.FINGERPRINT_CHROMIUM,
        fingerprint_seed=246810,
        status=SandboxStatus.RUNNING,
        workspace_dir=workspace,
        downloads_dir=workspace / "downloads",
        uploads_dir=workspace / "uploads",
        browser_profile_dir=workspace / "browser-profile",
    )
    reg.put(rec)

    loaded = SandboxRegistry()
    loaded.load_from_disk(
        base,
        workspace_subdir="workspace",
        downloads_subdir="downloads",
        uploads_subdir="uploads",
        browser_profile_subdir="browser-profile",
    )
    restored = loaded.get("sb_fp1")
    assert restored is not None
    assert restored.browser_engine == BrowserEngine.FINGERPRINT_CHROMIUM
    assert restored.fingerprint_seed == 246810


@pytest.mark.parametrize(
    "script_rel,expect_gtk",
    [
        ("apps/runtime-xvfb/scripts/start_browser.sh", True),
        ("apps/runtime-xpra/scripts/start_browser.sh", False),
    ],
)
def test_start_browser_sh_expands_fingerprint_chromium_args(tmp_path, runtime_module, script_rel, expect_gtk):
    stub_bin_dir = tmp_path / "bin"
    stub_bin_dir.mkdir()
    for tool in ("fcitx5-remote", "xdpyinfo", "sleep"):
        tool_path = stub_bin_dir / tool
        tool_path.write_text("#!/bin/sh\nexit 0\n")
        tool_path.chmod(0o755)

    args_out = tmp_path / "argv.json"
    fake_fp = tmp_path / "fake-fp-chrome"
    fake_fp.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(args_out)!r}).write_text(json.dumps(sys.argv[1:]))\n"
    )
    fake_fp.chmod(0o755)

    env = os.environ.copy()
    env.update({
        "PATH": f"{stub_bin_dir}:{env.get('PATH', '')}",
        "BROWSER_ENGINE": "fingerprint-chromium",
        "SANDBOX_ID": "sb_shell_test",
        "FINGERPRINT_CHROMIUM_BIN": str(fake_fp),
        "FINGERPRINT_CHROMIUM_HELPER": str(REPO_ROOT / "apps/runtime-common/fingerprint_chromium_runtime.py"),
        "PYTHON_BIN": sys.executable,
        "BROWSER_LOCALE": "en-US",
        "BROWSER_USER_DATA_DIR": str(tmp_path / "profile"),
        "BROWSER_DOWNLOAD_DIR": str(tmp_path / "downloads"),
        "HTTP_PROXY": "http://proxy.internal:8080",
        "HTTPS_PROXY": "http://proxy.internal:8443",
        "NO_PROXY": "localhost,127.0.0.1",
        "DEFAULT_URL": "https://example.org",
    })
    env.pop("FINGERPRINT_SEED", None)

    proc = subprocess.run(
        ["bash", str(REPO_ROOT / script_rel)],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    argv = json.loads(args_out.read_text())

    expected_seed = runtime_module.derive_fingerprint_seed("sb_shell_test")
    assert f"--fingerprint={expected_seed}" in argv
    assert "--fingerprint-brand=Chrome" in argv
    assert "--lang=en-US" in argv
    assert "--disable-blink-features=AutomationControlled" in argv
    assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in argv
    assert "--remote-debugging-address=127.0.0.1" in argv
    assert "--remote-debugging-port=9222" in argv
    assert f"--user-data-dir={tmp_path / 'profile'}" in argv
    assert "--proxy-server=http=http://proxy.internal:8080;https=http://proxy.internal:8443" in argv
    assert "--proxy-bypass-list=localhost,127.0.0.1" in argv
    assert ("--gtk-version=3" in argv) is expect_gtk
    assert argv[-2:] == ["--", "https://example.org"]

    # Custom FINGERPRINT_SEED overrides derived seed
    env["FINGERPRINT_SEED"] = "314159"
    proc2 = subprocess.run(
        ["bash", str(REPO_ROOT / script_rel)],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc2.returncode == 0, proc2.stderr
    argv2 = json.loads(args_out.read_text())
    assert "--fingerprint=314159" in argv2

    # Missing binary fails with clear error
    env["FINGERPRINT_CHROMIUM_BIN"] = str(tmp_path / "does-not-exist")
    proc_missing = subprocess.run(
        ["bash", str(REPO_ROOT / script_rel)],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_missing.returncode != 0
    assert "BINARY_MISSING" in proc_missing.stderr


def test_runtime_helper_launch_requires_linux_amd64(runtime_module, tmp_path, monkeypatch):
    fake_bin = tmp_path / "chrome"
    fake_bin.write_text("#!/bin/sh\n")
    fake_bin.chmod(stat.S_IRWXU)

    monkeypatch.setattr(runtime_module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(runtime_module.platform, "machine", lambda: "aarch64")
    with pytest.raises(runtime_module.RuntimeFailure) as exc:
        runtime_module.launch({"FINGERPRINT_CHROMIUM_BIN": str(fake_bin), "SANDBOX_ID": "sb_1"})
    assert exc.value.code == "UNSUPPORTED_PLATFORM"


def test_docker_adapter_escapes_comma_in_binary_dir_mount(tmp_path, monkeypatch):
    binary_dir = tmp_path / "fp,chromium,build"
    binary_dir.mkdir()
    binary = binary_dir / "chrome"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    settings = get_settings()
    settings.fingerprint_chromium_enabled = True
    settings.fingerprint_chromium_binary_dir = binary_dir
    settings.fingerprint_chromium_binary = "chrome"

    assert fingerprint_chromium_unavailable_reason() is None

    adapter = DockerAdapter()
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if cmd[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="cid-comma\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout='[{"NetworkSettings":{"Networks":{"bridge":{"IPAddress":"172.18.0.11"}}}}]', stderr="",
            )
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr("app.services.docker_adapter.subprocess.run", fake_run)
    workspace = tmp_path / "sb_comma/workspace"
    workspace.mkdir(parents=True)
    result = adapter.create_container(
        sandbox_id="sb_comma",
        kind=SandboxKind.XVFB_VNC,
        browser_engine=BrowserEngine.FINGERPRINT_CHROMIUM,
        workspace_dir=workspace,
        width=1280,
        height=720,
        default_url=None,
        image=None,
    )
    assert result.container_id == "cid-comma"
    docker_run = calls[1]
    mount_spec = docker_run[docker_run.index("--mount") + 1]
    parsed_fields = next(csv.reader([mount_spec]))
    assert parsed_fields == [
        "type=bind",
        f"src={binary_dir}",
        "dst=/opt/verge/fingerprint-chromium",
        "readonly",
    ]


def test_reconcile_and_health_checks_probe_fingerprint_chromium_cdp(tmp_path, monkeypatch):
    workspace = tmp_path / "sb_fp_health/workspace"
    workspace.mkdir(parents=True)
    sandbox = SandboxRecord(
        id="sb_fp_health",
        kind=SandboxKind.XVFB_VNC,
        browser_engine=BrowserEngine.FINGERPRINT_CHROMIUM,
        status=SandboxStatus.DEGRADED,
        container_id="cid-fp-health",
        workspace_dir=workspace,
        downloads_dir=workspace / "downloads",
        uploads_dir=workspace / "uploads",
        browser_profile_dir=workspace / "browser-profile",
        metadata={"runtime_error": "previous failure"},
    )
    registry.put(sandbox)

    monkeypatch.setattr(
        docker_adapter,
        "list_managed_container_refs",
        lambda: [ManagedContainer(container_id="cid-fp-health", sandbox_id="sb_fp_health")],
    )
    monkeypatch.setattr(docker_adapter, "container_exists", lambda cid: cid == "cid-fp-health")
    monkeypatch.setattr(docker_adapter, "inspect_container_ip", lambda _: "172.18.0.22")

    _reconcile_runtime_state()
    reconciled = registry.get("sb_fp_health")
    assert reconciled is not None
    assert reconciled.status == SandboxStatus.STARTING

    # Simulate RUNNING with broken CDP: sync health check degrades sandbox
    reconciled.status = SandboxStatus.RUNNING
    registry.put(reconciled)
    monkeypatch.setattr("app.services.lifecycle.httpx.get", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("conn refused")))
    monkeypatch.setattr(browser_service, "_browser_version_via_exec", lambda _: {})

    _check_container_health()
    degraded = registry.get("sb_fp_health")
    assert degraded is not None
    assert degraded.status == SandboxStatus.DEGRADED
    assert "CDP" in str(degraded.metadata.get("runtime_error", ""))

    # Simulate RUNNING with broken CDP: async health check degrades sandbox
    degraded.status = SandboxStatus.RUNNING
    degraded.metadata.pop("runtime_error", None)
    registry.put(degraded)

    async def fake_broken_version(_):
        return {}

    monkeypatch.setattr(browser_service, "browser_version", fake_broken_version)
    asyncio.run(_check_container_health_async())
    degraded_async = registry.get("sb_fp_health")
    assert degraded_async is not None
    assert degraded_async.status == SandboxStatus.DEGRADED
    assert "CDP" in str(degraded_async.metadata.get("runtime_error", ""))

    # Simulate RUNNING with healthy CDP: async health check keeps RUNNING
    degraded_async.status = SandboxStatus.RUNNING
    degraded_async.metadata.pop("runtime_error", None)
    registry.put(degraded_async)

    async def fake_ok_version(_):
        return {"webSocketDebuggerUrl": "ws://172.18.0.22:9223/devtools/browser/abc"}

    monkeypatch.setattr(browser_service, "browser_version", fake_ok_version)
    asyncio.run(_check_container_health_async())
    healthy = registry.get("sb_fp_health")
    assert healthy is not None
    assert healthy.status == SandboxStatus.RUNNING
