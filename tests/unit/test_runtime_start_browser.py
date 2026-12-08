from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.models.sandbox import SandboxRecord, SandboxStatus
from app.schemas.sandbox import CreateSandboxRequest
from app.services.registry import SandboxRegistry

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_SCRIPTS = [
    ("xvfb", REPO_ROOT / "apps/runtime-xvfb/scripts/start_browser.sh"),
    ("xpra", REPO_ROOT / "apps/runtime-xpra/scripts/start_browser.sh"),
]


def _run_start_browser(script: Path, tmp_path: Path, extra_env: dict[str, str] | None = None) -> dict[str, object]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    record_file = tmp_path / "chromium-invocation.json"

    chromium_stub = bin_dir / "chromium"
    chromium_stub.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"with open({str(record_file)!r}, 'w', encoding='utf-8') as f:\n"
        "    json.dump({'argv': sys.argv[1:], 'env': {k: os.environ.get(k) for k in ('LANG', 'LC_ALL', 'LC_CTYPE', 'TZ', 'BROWSER_LOCALE')}}, f)\n",
        encoding="utf-8",
    )
    chromium_stub.chmod(chromium_stub.stat().st_mode | stat.S_IEXEC)

    for helper in ("fcitx5-remote", "xdpyinfo"):
        helper_stub = bin_dir / helper
        helper_stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        helper_stub.chmod(helper_stub.stat().st_mode | stat.S_IEXEC)

    # Stub sleep so the background fcitx loop exits quickly without lingering.
    sleep_stub = bin_dir / "sleep"
    sleep_stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    sleep_stub.chmod(sleep_stub.stat().st_mode | stat.S_IEXEC)

    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(tmp_path),
        "BROWSER_USER_DATA_DIR": str(tmp_path / "profile"),
        "BROWSER_DOWNLOAD_DIR": str(tmp_path / "downloads"),
        "DEFAULT_URL": "about:blank",
    }
    if extra_env:
        env.update(extra_env)

    proc = subprocess.run(
        ["bash", str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"{script.name} failed: {proc.stderr}\n{proc.stdout}"
    return json.loads(record_file.read_text(encoding="utf-8"))


@pytest.mark.parametrize(("runtime_name", "script"), RUNTIME_SCRIPTS)
def test_start_browser_hardened_chromium_flags_and_defaults(runtime_name: str, script: Path, tmp_path: Path) -> None:
    recorded = _run_start_browser(script, tmp_path / runtime_name)
    argv = recorded["argv"]
    env = recorded["env"]

    assert "--disable-blink-features=AutomationControlled" in argv
    assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in argv
    assert "--disable-popup-blocking" not in argv
    assert "--remote-debugging-address=127.0.0.1" in argv
    assert "--remote-debugging-address=0.0.0.0" not in argv
    assert "--lang=zh-CN" in argv
    assert "--window-size=1440,900" in argv
    assert env["LANG"] == "zh_CN.UTF-8"
    assert env["LC_ALL"] == "zh_CN.UTF-8"


@pytest.mark.parametrize(("runtime_name", "script"), RUNTIME_SCRIPTS)
def test_start_browser_applies_dynamic_locale_timezone_and_resolution(runtime_name: str, script: Path, tmp_path: Path) -> None:
    recorded = _run_start_browser(
        script,
        tmp_path / runtime_name,
        extra_env={
            "BROWSER_LOCALE": "en-US",
            "LANG": "en_US.UTF-8",
            "LC_ALL": "en_US.UTF-8",
            "TZ": "America/New_York",
            "BROWSER_WINDOW_WIDTH": "1920",
            "BROWSER_WINDOW_HEIGHT": "1080",
        },
    )
    argv = recorded["argv"]
    env = recorded["env"]

    assert "--lang=en-US" in argv
    assert "--lang=zh-CN" not in argv
    assert "--window-size=1920,1080" in argv
    assert env["LANG"] == "en_US.UTF-8"
    assert env["LC_ALL"] == "en_US.UTF-8"
    assert env["LC_CTYPE"] == "en_US.UTF-8"
    assert env["TZ"] == "America/New_York"


def test_create_sandbox_schema_defaults_and_custom_resolution() -> None:
    default_req = CreateSandboxRequest()
    assert default_req.width == 1440
    assert default_req.height == 900
    assert default_req.timezone is None
    assert default_req.locale is None

    custom_req = CreateSandboxRequest(width=1920, height=1080, timezone="Asia/Shanghai", locale="zh-CN")
    assert custom_req.width == 1920
    assert custom_req.height == 1080
    assert custom_req.timezone == "Asia/Shanghai"
    assert custom_req.locale == "zh-CN"


@pytest.mark.parametrize("tz", ["UTC", "Asia/Shanghai", "America/New_York", "Europe/London"])
def test_create_sandbox_schema_accepts_valid_timezones(tz: str) -> None:
    req = CreateSandboxRequest(timezone=tz)
    assert req.timezone == tz


@pytest.mark.parametrize("bad_tz", ["", "Mars/Olympus", "Asia/Shanghai; id", "../etc/passwd", "/Asia/Shanghai", "Asia/Shanghai\nfoo"])
def test_create_sandbox_schema_rejects_invalid_timezones(bad_tz: str) -> None:
    with pytest.raises(ValidationError):
        CreateSandboxRequest(timezone=bad_tz)


@pytest.mark.parametrize(
    ("raw_loc", "expected"),
    [
        ("en-US", "en-US"),
        ("EN-US", "en-US"),
        ("zh-CN", "zh-CN"),
        ("ja-JP", "ja-JP"),
        ("zh-Hans-CN", "zh-Hans-CN"),
        ("zh-hans-cn", "zh-Hans-CN"),
        ("zh-HANS", "zh-Hans"),
        ("es-419", "es-419"),
        ("en", "en"),
        ("EN", "en"),
    ],
)
def test_create_sandbox_schema_accepts_and_normalizes_valid_locales(raw_loc: str, expected: str) -> None:
    req = CreateSandboxRequest(locale=raw_loc)
    assert req.locale == expected


@pytest.mark.parametrize(
    "bad_loc",
    ["", "en_US", "zh-CN; id", "../bad", "123", "en-US-US", "en-US-Hans", "en-USA", "en-12", "en-US$(whoami)"],
)
def test_create_sandbox_schema_rejects_invalid_locales(bad_loc: str) -> None:
    with pytest.raises(ValidationError):
        CreateSandboxRequest(locale=bad_loc)


def test_registry_persists_timezone_and_locale(tmp_path: Path) -> None:
    reg = SandboxRegistry()
    workspace = tmp_path / "sb_tz" / "workspace"
    workspace.mkdir(parents=True)
    record = SandboxRecord(
        id="sb_tz",
        status=SandboxStatus.RUNNING,
        timezone="America/New_York",
        locale="en-US",
        workspace_dir=workspace,
        downloads_dir=workspace / "downloads",
        uploads_dir=workspace / "uploads",
        browser_profile_dir=workspace / "browser-profile",
    )
    reg.put(record)

    reloaded = SandboxRegistry()
    reloaded.load_from_disk(
        tmp_path,
        workspace_subdir="workspace",
        downloads_subdir="downloads",
        uploads_subdir="uploads",
        browser_profile_subdir="browser-profile",
    )
    loaded = reloaded.get("sb_tz")
    assert loaded is not None
    assert loaded.width == 1440
    assert loaded.height == 900
    assert loaded.timezone == "America/New_York"
    assert loaded.locale == "en-US"


def test_runtime_dockerfiles_pin_matching_bookworm_baseline() -> None:
    xvfb_df = (REPO_ROOT / "docker/runtime-xvfb.Dockerfile").read_text(encoding="utf-8")
    xpra_df = (REPO_ROOT / "docker/runtime-xpra.Dockerfile").read_text(encoding="utf-8")

    xvfb_from = next(line for line in xvfb_df.splitlines() if line.startswith("FROM "))
    xpra_from = next(line for line in xpra_df.splitlines() if line.startswith("FROM "))
    assert xvfb_from == "FROM python:3.11-slim-bookworm"
    assert xpra_from == "FROM python:3.11-slim-bookworm"
    assert "XVFB_WHD=1440x900x24" in xvfb_df
    assert "BROWSER_WINDOW_WIDTH=1440" in xvfb_df
    assert "BROWSER_WINDOW_HEIGHT=900" in xvfb_df
    assert "BROWSER_WINDOW_WIDTH=1440" in xpra_df
    assert "BROWSER_WINDOW_HEIGHT=900" in xpra_df
    assert "tzdata" in xvfb_df
    assert "tzdata" in xpra_df
    assert "chromium-l10n" in xvfb_df
    assert "chromium-l10n" in xpra_df
