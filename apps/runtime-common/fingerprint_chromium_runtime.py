"""Runtime helper for the optional fingerprint-chromium engine."""
from __future__ import annotations

import argparse
import hashlib
import os
import platform
import re
import sys
from collections.abc import Mapping
from pathlib import Path

DEFAULT_BINARY_PATH = "/opt/verge/fingerprint-chromium/chrome"
DEFAULT_BRAND = "Chrome"
MAX_FINGERPRINT_SEED = 2_147_483_647
ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")


class RuntimeFailure(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def require_platform() -> None:
    if platform.system() != "Linux" or platform.machine() not in {"x86_64", "amd64"}:
        raise RuntimeFailure(
            "UNSUPPORTED_PLATFORM",
            "fingerprint-chromium requires a Linux x86_64 (amd64) container runtime.",
        )


def validate_seed(raw: str | int | None) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise RuntimeFailure("INVALID_SEED", "FINGERPRINT_SEED must be a positive 32-bit integer.")
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            raise RuntimeFailure("INVALID_SEED", "FINGERPRINT_SEED must not be empty.")
        if not ASCII_DIGITS_RE.fullmatch(stripped):
            raise RuntimeFailure(
                "INVALID_SEED",
                "FINGERPRINT_SEED must be a positive 32-bit ASCII decimal integer.",
            )
        seed = int(stripped)
    elif isinstance(raw, int):
        seed = raw
    else:
        raise RuntimeFailure("INVALID_SEED", "FINGERPRINT_SEED must be a positive 32-bit integer.")
    if not 1 <= seed <= MAX_FINGERPRINT_SEED:
        raise RuntimeFailure(
            "INVALID_SEED",
            f"FINGERPRINT_SEED must be between 1 and {MAX_FINGERPRINT_SEED}.",
        )
    return seed


def derive_fingerprint_seed(sandbox_id: str) -> int:
    digest = hashlib.sha256(f"verge-fingerprint-chromium:{sandbox_id}".encode("utf-8")).digest()
    value = int.from_bytes(digest[:4], "big") & 0x7FFFFFFF
    return value if value > 0 else 1


def resolve_seed(env: Mapping[str, str]) -> int:
    explicit = validate_seed(env.get("FINGERPRINT_SEED"))
    if explicit is not None:
        return explicit
    sandbox_id = (env.get("SANDBOX_ID") or "default").strip() or "default"
    return derive_fingerprint_seed(sandbox_id)


def resolve_binary(env: Mapping[str, str]) -> Path:
    binary = Path(env.get("FINGERPRINT_CHROMIUM_BIN") or DEFAULT_BINARY_PATH)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise RuntimeFailure(
            "BINARY_MISSING",
            f"fingerprint-chromium binary not found or not executable at {binary}; "
            "mount a Linux x86_64 build at /opt/verge/fingerprint-chromium.",
        )
    return binary


def launch_args(
    binary: Path,
    env: Mapping[str, str],
    *,
    gtk_x11: bool = True,
    gpu_flags: list[str] | None = None,
    proxy_flags: list[str] | None = None,
) -> list[str]:
    try:
        width = int(env.get("BROWSER_WINDOW_WIDTH", "1440"))
        height = int(env.get("BROWSER_WINDOW_HEIGHT", "900"))
    except ValueError as exc:
        raise RuntimeFailure("INVALID_DISPLAY", "Browser dimensions must be integers.") from exc
    if not 320 <= width <= 7680 or not 240 <= height <= 4320:
        raise RuntimeFailure("INVALID_DISPLAY", "Browser dimensions are out of range.")

    seed = resolve_seed(env)
    brand = (env.get("FINGERPRINT_BRAND") or DEFAULT_BRAND).strip() or DEFAULT_BRAND
    locale = env.get("BROWSER_LOCALE") or "zh-CN"
    display = env.get("DISPLAY") or ":99"
    user_data_dir = env.get("BROWSER_USER_DATA_DIR") or "/workspace/browser-profile"
    default_url = env.get("DEFAULT_URL") or "https://github.com/zzzgydi/verge-browser"

    args = [
        str(binary),
        f"--fingerprint={seed}",
        f"--fingerprint-brand={brand}",
        f"--lang={locale}",
    ]
    if gtk_x11:
        args.extend([
            "--gtk-version=3",
            "--enable-features=UseOzonePlatform",
            "--ozone-platform=x11",
            "--enable-input-method-proxy",
        ])
    args.extend([
        f"--display={display}",
        "--no-sandbox",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-dev-shm-usage",
        "--disable-blink-features=AutomationControlled",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    ])
    args.extend(gpu_flags if gpu_flags is not None else ["--disable-gpu"])
    args.append("--disable-features=TranslateUI")

    if proxy_flags is not None:
        args.extend(proxy_flags)
    else:
        http_proxy = env.get("HTTP_PROXY", "")
        https_proxy = env.get("HTTPS_PROXY", "")
        if http_proxy or https_proxy:
            proxy = f"http={http_proxy};https={https_proxy}" if http_proxy and https_proxy else http_proxy or https_proxy
            args.append(f"--proxy-server={proxy}")
        no_proxy = env.get("NO_PROXY", "")
        if no_proxy:
            args.append(f"--proxy-bypass-list={no_proxy}")

    args.extend([
        "--window-position=0,0",
        f"--window-size={width},{height}",
        "--start-maximized",
        f"--user-data-dir={user_data_dir}",
        "--remote-debugging-address=127.0.0.1",
        "--remote-debugging-port=9222",
        "--disk-cache-dir=/tmp/chrome-cache",
        "--force-color-profile=srgb",
        "--",
        default_url,
    ])
    return args


def launch(
    env: Mapping[str, str],
    *,
    gtk_x11: bool = True,
    gpu_flags: list[str] | None = None,
    proxy_flags: list[str] | None = None,
) -> None:
    require_platform()
    binary = resolve_binary(env)
    args = launch_args(binary, env, gtk_x11=gtk_x11, gpu_flags=gpu_flags, proxy_flags=proxy_flags)
    os.execv(args[0], args)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fingerprint_chromium_runtime")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("resolve-seed")

    launch_parser = subparsers.add_parser("launch")
    launch_parser.add_argument("--no-gtk-x11", action="store_true")
    launch_parser.add_argument("--gpu-flag", action="append", default=None)
    launch_parser.add_argument("--proxy-flag", action="append", default=None)

    args = parser.parse_args(argv)
    try:
        if args.command == "resolve-seed":
            print(resolve_seed(os.environ))
            return 0
        launch(
            os.environ,
            gtk_x11=not args.no_gtk_x11,
            gpu_flags=args.gpu_flag,
            proxy_flags=args.proxy_flag,
        )
        return 0
    except RuntimeFailure as exc:
        print(f"{exc.code}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
