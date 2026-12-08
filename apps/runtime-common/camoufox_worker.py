"""Managed, single-owner Camoufox session. Reuses camoufox-cli's ref/command engine."""

import base64
import json
import os
from pathlib import Path
import signal
import socket
import sys
import time
from urllib.parse import urlparse

SOCKET = "/run/sandbox/camoufox.sock"
MAX_WORKER_LINE_BYTES = 16 * 1024 * 1024
MAX_UNOPENED_ORIGINS = 10
STATE_IMPORT_NAV_BUDGET_SEC = 30.0
STATE_IMPORT_PER_ORIGIN_TIMEOUT_SEC = 5.0

_CAMOUFOX_SCRIPT_LOCALE_FALLBACKS: dict[str, str] = {
    "zh-hans": "zh-CN",
    "zh-hant": "zh-TW",
    "sr-latn": "sr-RS",
    "sr-cyrl": "sr-RS",
}


def normalize_camoufox_locale(locale: str | None) -> str:
    """Map script-only BCP-47 tags to region-qualified locales accepted by Camoufox 0.4.11."""
    if not locale or not locale.strip():
        return "en-US"
    cleaned = locale.strip()
    lower = cleaned.lower()
    if lower in _CAMOUFOX_SCRIPT_LOCALE_FALLBACKS:
        return _CAMOUFOX_SCRIPT_LOCALE_FALLBACKS[lower]
    parts = cleaned.split("-")
    if len(parts) == 2 and len(parts[1]) == 4 and parts[1].isalpha():
        # Camoufox 0.4.11 raises InvalidLocale for hyphenated tags without a region (lang-Script).
        return parts[0].lower()
    return cleaned


def _extract_origin(url: str) -> str | None:
    if not url or not isinstance(url, str):
        return None
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    hostname = parsed.hostname
    if ":" in hostname:
        host = f"[{hostname.strip('[]').lower()}]"
    else:
        try:
            host = hostname.lower().encode("idna").decode("ascii")
        except UnicodeError:
            return None
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    if port is not None:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def read_command_line(reader, max_bytes: int = MAX_WORKER_LINE_BYTES) -> dict:
    raw = reader.readline(max_bytes + 1)
    if not raw:
        raise ValueError("empty command payload")
    if len(raw) > max_bytes or not raw.endswith(b"\n"):
        raise ValueError("payload exceeds worker line limit")
    return json.loads(raw)


def _to_playwright_cookie(cookie: dict) -> dict:
    out = {
        "name": cookie["name"],
        "value": cookie.get("value", ""),
        "domain": cookie["domain"],
        "path": cookie.get("path") or "/",
        "httpOnly": bool(cookie.get("httpOnly", False)),
        "secure": bool(cookie.get("secure", False)),
        "sameSite": cookie.get("sameSite") or "Lax",
    }
    expires = cookie.get("expires")
    if expires is not None and float(expires) > 0:
        out["expires"] = float(expires)
    return out


def handle_state_export(context, params: dict) -> dict:
    include_local_storage = bool(params.get("include_local_storage", True))
    state = context.storage_state()
    origins = state.get("origins", []) if include_local_storage else []
    urls = [
        p.url
        for p in context.pages
        if not p.is_closed() and isinstance(p.url, str) and p.url.startswith(("http://", "https://"))
    ]
    return {
        "cookies": state.get("cookies", []),
        "origins": origins,
        "urls": urls,
    }


def _write_local_storage(page, expected_origin: str, items: list[dict]) -> bool:
    pairs = [[item["name"], item.get("value", "")] for item in items]
    result = page.evaluate(
        "([expected, items]) => { if (window.location.origin !== expected) { return { ok: false }; } for (const [k, v] of items) { window.localStorage.setItem(k, v); } return { ok: true, count: items.length }; }",
        [expected_origin, pairs],
    )
    return isinstance(result, dict) and bool(result.get("ok"))


def _send_response(conn, response: dict) -> None:
    payload = (json.dumps(response) + "\n").encode()
    try:
        conn.sendall(payload)
    except (BrokenPipeError, ConnectionResetError, OSError) as exc:
        print(f"camoufox_worker: client disconnected before response completed ({type(exc).__name__})", file=sys.stderr, flush=True)


def handle_state_import(
    context,
    view,
    params: dict,
    ref_registry_cls,
    *,
    nav_budget_sec: float = STATE_IMPORT_NAV_BUDGET_SEC,
) -> dict:
    mode = params.get("mode", "merge")
    cookies_imported = 0
    cookies_failed = 0
    origins_imported = 0
    origins_skipped = 0
    local_storage_items_imported = 0
    restored_url: str | None = None
    warnings: list[str] = []

    if mode == "replace":
        context.clear_cookies()

    raw_cookies = params.get("cookies") or []
    if raw_cookies:
        pw_cookies: list[dict] = []
        for raw_cookie in raw_cookies:
            if raw_cookie.get("partitionKey") is not None:
                cookies_failed += 1
                warnings.append(
                    f"skipped partitioned cookie '{raw_cookie.get('name', '')}' for domain "
                    f"'{raw_cookie.get('domain', '')}': partitionKey is not supported by camoufox"
                )
                continue
            pw_cookies.append(_to_playwright_cookie(raw_cookie))
        if pw_cookies:
            try:
                context.add_cookies(pw_cookies)
                cookies_imported = len(pw_cookies)
            except Exception:
                for pw_cookie in pw_cookies:
                    try:
                        context.add_cookies([pw_cookie])
                        cookies_imported += 1
                    except Exception:
                        cookies_failed += 1
                        warnings.append(
                            f"failed to import cookie '{pw_cookie['name']}' for domain '{pw_cookie['domain']}'"
                        )

    if params.get("inject_local_storage", True) and params.get("origins"):
        open_pages = {}
        for page in context.pages:
            if page.is_closed():
                continue
            origin = _extract_origin(getattr(page, "url", ""))
            if origin and origin not in open_pages:
                open_pages[origin] = page

        unopened_count = 0
        nav_deadline = time.monotonic() + nav_budget_sec
        for origin_entry in params.get("origins") or []:
            origin = _extract_origin(origin_entry.get("origin", ""))
            items = origin_entry.get("localStorage") or []
            if not origin or not items:
                continue
            if origin in open_pages:
                origin_matched = False
                try:
                    origin_matched = _write_local_storage(open_pages[origin], origin, items)
                    if origin_matched:
                        origins_imported += 1
                        local_storage_items_imported += len(items)
                except Exception:
                    origins_skipped += 1
                    warnings.append(f"failed to inject localStorage for origin '{origin}'")
                    origin_matched = True
                if origin_matched:
                    continue

            if unopened_count >= MAX_UNOPENED_ORIGINS:
                origins_skipped += 1
                warnings.append(
                    f"skipped localStorage for unopened origin '{origin}': "
                    f"limit of {MAX_UNOPENED_ORIGINS} unopened origins reached"
                )
                continue

            remaining_sec = nav_deadline - time.monotonic()
            if remaining_sec <= 0:
                origins_skipped += 1
                warnings.append(
                    f"skipped localStorage for unopened origin '{origin}': navigation time budget exhausted"
                )
                continue

            unopened_count += 1
            temp_page = None
            try:
                temp_page = context.new_page()

                def _intercept(route, target_origin=origin):
                    if _extract_origin(route.request.url) == target_origin:
                        route.fulfill(
                            status=200,
                            content_type="text/html; charset=utf-8",
                            body="<!doctype html><html><body></body></html>",
                        )
                    else:
                        route.abort()

                temp_page.route("**/*", _intercept)
                timeout_ms = max(1, int(min(STATE_IMPORT_PER_ORIGIN_TIMEOUT_SEC, remaining_sec) * 1000))
                temp_page.goto(f"{origin}/", wait_until="domcontentloaded", timeout=timeout_ms)
                if not _write_local_storage(temp_page, origin, items):
                    raise RuntimeError("origin mismatch on temporary page")
                origins_imported += 1
                local_storage_items_imported += len(items)
            except Exception:
                origins_skipped += 1
                warnings.append(f"failed to inject localStorage for origin '{origin}'")
            finally:
                if temp_page is not None:
                    try:
                        temp_page.close()
                    except Exception:
                        pass

    restore_url = params.get("restore_url")
    if restore_url:
        try:
            page = view.get_page(create=True)
            page.goto(restore_url, wait_until="domcontentloaded")
            view._manager.state(view.tab).refs = ref_registry_cls()
            page.bring_to_front()
            restored_url = restore_url
        except Exception:
            warnings.append(f"failed to navigate to restore_url '{restore_url}'")

    return {
        "mode": mode,
        "cookies_imported": cookies_imported,
        "cookies_failed": cookies_failed,
        "origins_imported": origins_imported,
        "origins_skipped": origins_skipped,
        "local_storage_items_imported": local_storage_items_imported,
        "restored_url": restored_url,
        "warnings": warnings,
    }


def main():
    from camoufox.addons import DefaultAddons
    from camoufox.sync_api import Camoufox
    from camoufox_cli.browser import BrowserManager, TabView
    from camoufox_cli.commands import execute, _resolve_ref
    from camoufox_cli.identity import load_or_create, to_launch_kwargs
    from camoufox_cli.refs import RefRegistry

    profile = os.environ.get("BROWSER_USER_DATA_DIR", "/workspace/browser-profile")
    locale = normalize_camoufox_locale(os.environ.get("BROWSER_LOCALE"))
    identity = load_or_create(profile, locale=locale, proxy=None, geoip=False)
    options = to_launch_kwargs(identity)
    manager = BrowserManager()
    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    Path(SOCKET).unlink(missing_ok=True)
    # No private Xvfb, auto-spawn, idle watchdog or implicit browser recovery.
    with Camoufox(
        **options,
        headless=False,
        persistent_context=True,
        user_data_dir=profile,
        i_know_what_im_doing=True,
        exclude_addons=[DefaultAddons.UBO],
        no_viewport=True,
        accept_downloads=True,
        downloads_path="/workspace/downloads",
        window=(int(os.environ.get("BROWSER_WINDOW_WIDTH", "1440")), int(os.environ.get("BROWSER_WINDOW_HEIGHT", "900"))),
    ) as context:
        context.set_default_timeout(10000)
        context.set_default_navigation_timeout(20000)
        manager._context = context
        page = context.pages[0] if context.pages else context.new_page()
        manager.state("default").page = page
        attached = set()

        def attach(page):
            if page in attached:
                return
            attached.add(page)
            page.on("close", lambda: attached.discard(page))

            def invalidate(frame):
                if frame == page.main_frame:
                    for state in manager._tabs.values():
                        if state.page == page:
                            state.refs = RefRegistry()

            page.on("framenavigated", invalidate)
            page.on(
                "download", lambda download: download.save_as(str(Path("/workspace/downloads") / Path(download.suggested_filename).name))
            )

        for page in context.pages:
            attach(page)
        context.on("page", attach)
        page.goto(os.environ.get("DEFAULT_URL", "about:blank"), wait_until="domcontentloaded")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(SOCKET)
            os.chmod(SOCKET, 0o600)
            server.listen(16)
            server.settimeout(0.2)
            try:
                while running:
                    # Pump Playwright events while humans browse or downloads finish.
                    page = next((p for p in context.pages if not p.is_closed()), None)
                    if page is not None:
                        page.wait_for_timeout(20)
                    try:
                        conn, _ = server.accept()
                    except socket.timeout:
                        continue
                    with conn:
                        conn.settimeout(60)
                        try:
                            command = read_command_line(conn.makefile("rb"))
                            action = command["action"]
                            params = command.get("params", {})
                            view = TabView(manager, command.get("tab", "default"))
                            if action == "status":
                                page = manager.state("default").page
                                if page is None or page.is_closed():
                                    page = next((p for p in context.pages if not p.is_closed()), None)
                                if page is None:
                                    raise RuntimeError("No open page; use the session or explicitly restart the browser")
                                data = {
                                    "ready": True,
                                    "url": page.url,
                                    "version": page.evaluate("navigator.userAgent"),
                                    "viewport": page.evaluate(
                                        "({width:innerWidth,height:innerHeight,x:mozInnerScreenX-screenX,y:mozInnerScreenY-screenY})"
                                    ),
                                }
                            elif action == "stop":
                                # Close synchronously before acknowledging that the profile is saved.
                                context.close()
                                running = False
                                data = {"stopped": True}
                            elif action == "open":
                                page = view.get_page(create=True)
                                page.goto(params["url"], wait_until="domcontentloaded")
                                view._manager.state(view.tab).refs = RefRegistry()
                                page.bring_to_front()
                                data = {"url": page.url, "title": page.title()}
                            elif action == "click":
                                _resolve_ref(view, params["ref"]).click()
                                view._manager.state(view.tab).refs = RefRegistry()
                                data = {"url": view.get_page().url}
                            elif action == "upload":
                                path = Path(params["path"]).resolve()
                                if not path.is_relative_to("/workspace/uploads") or not path.is_file():
                                    raise ValueError("Upload path must be a file inside /workspace/uploads")
                                view.get_page().locator(params["selector"]).set_input_files(str(path))
                                data = {"uploaded": str(path)}
                            elif action == "screenshot":
                                image = view.get_page().screenshot(full_page=params.get("full", False))
                                data = {"data_base64": base64.b64encode(image).decode()}
                            elif action == "state_export":
                                data = handle_state_export(context, params)
                            elif action == "state_import":
                                data = handle_state_import(context, view, params, RefRegistry)
                            elif action in {"snapshot", "fill", "press", "text", "tabs", "switch", "url", "title"}:
                                response = execute(manager, {"id": "verge", **command})
                                # Upstream acknowledges fill/press without a data member.
                                if response.get("success"):
                                    response.setdefault("data", {})
                                if action in {"fill", "press"}:
                                    view._manager.state(view.tab).refs = RefRegistry()
                                _send_response(conn, response)
                                continue
                            else:
                                raise ValueError(f"Unsupported managed command: {action}")
                            response = {"success": True, "data": data}
                        except Exception as exc:
                            response = {"success": False, "error": str(exc)}
                        _send_response(conn, response)
            finally:
                Path(SOCKET).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
