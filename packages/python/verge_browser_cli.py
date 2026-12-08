from __future__ import annotations

import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import secrets
import sys
from typing import Any
from urllib.parse import urlparse

from verge_browser import (
    VergeAuthError,
    VergeClient,
    VergeConfigError,
    VergeConflictError,
    VergeError,
    VergeNotFoundError,
    VergeServerError,
    VergeValidationError,
)

EXIT_OK = 0
EXIT_SERVER = 1
EXIT_CONFIG = 2
EXIT_AUTH = 3
EXIT_NOT_FOUND = 4
EXIT_CONFLICT = 5
EXIT_VALIDATION = 6


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="verge-browser")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--token", default=None)
    parser.add_argument("--json", action="store_true", dest="json_output", default=argparse.SUPPRESS)

    subparsers = parser.add_subparsers(dest="command", required=True)

    # Shared parent parser for common options on subcommands
    parent_parser = argparse.ArgumentParser(add_help=False)
    parent_parser.add_argument("--json", action="store_true", dest="json_output", default=argparse.SUPPRESS)
    sandbox = subparsers.add_parser("sandbox", parents=[parent_parser])
    sandbox_subparsers = sandbox.add_subparsers(dest="sandbox_command", required=True)

    sandbox_subparsers.add_parser("list", parents=[parent_parser])

    create = sandbox_subparsers.add_parser("create", parents=[parent_parser])
    create.add_argument("--alias", default=None)
    create.add_argument("--kind", default="xvfb_vnc", choices=["xvfb_vnc", "xpra"])
    create.add_argument(
        "--browser-engine",
        default="chromium",
        choices=["chromium", "cloakbrowser", "camoufox", "fingerprint-chromium"],
    )
    create.add_argument("--fingerprint-seed", type=int, default=None, dest="fingerprint_seed")
    create.add_argument("--width", type=int, default=1440)
    create.add_argument("--height", type=int, default=900)
    create.add_argument("--timezone", default=None)
    create.add_argument("--locale", default=None)
    create.add_argument("--enable-gpu", action="store_true", default=False)
    create.add_argument("--default-url", default=None)
    create.add_argument("--image", default=None)
    create.add_argument("--http-proxy", default=None, dest="http_proxy")
    create.add_argument("--https-proxy", default=None, dest="https_proxy")
    create.add_argument("--no-proxy", default=None, dest="no_proxy")
    create.add_argument("--state-file", default=None, dest="state_file")
    create.add_argument("--state-mode", default="merge", choices=["merge", "replace"], dest="state_mode")
    create.add_argument("--restore-url", default=None, dest="restore_url")

    get_cmd = sandbox_subparsers.add_parser("get", parents=[parent_parser])
    get_cmd.add_argument("id_or_alias")

    update = sandbox_subparsers.add_parser("update", parents=[parent_parser])
    update.add_argument("id_or_alias")
    update.add_argument("--alias", required=True)

    for name in ("pause", "resume", "rm", "restart", "cdp", "session"):
        cmd = sandbox_subparsers.add_parser(name, parents=[parent_parser])
        cmd.add_argument("id_or_alias")
        if name in {"cdp", "session"}:
            cmd.add_argument("--mode", choices=["one_time", "reusable", "permanent"], default="reusable" if name == "cdp" else "one_time")
            cmd.add_argument("--ttl-sec", type=int, default=None)

    # Browser subcommand
    browser = subparsers.add_parser("browser", parents=[parent_parser])
    browser_subparsers = browser.add_subparsers(dest="browser_command", required=True)

    screenshot = browser_subparsers.add_parser("screenshot", parents=[parent_parser])
    screenshot.add_argument("id_or_alias")
    screenshot.add_argument("--type", default="page", choices=["window", "page"])
    screenshot.add_argument("--format", default="jpeg", choices=["png", "jpeg", "webp"])
    screenshot.add_argument("--target-id", default=None)
    screenshot.add_argument("--output", default=None, help="Write screenshot to file")

    actions = browser_subparsers.add_parser("actions", parents=[parent_parser])
    actions.add_argument("id_or_alias")
    actions.add_argument("--input", required=True, help="JSON file with actions payload")

    for action, fields in {
        "open": ["url"], "snapshot": [], "click": ["ref"], "fill": ["ref", "text"],
        "press": ["key"], "text": ["target"], "tabs": [], "switch": ["index"],
        "url": [], "title": [], "upload": ["selector", "path"],
    }.items():
        cmd = browser_subparsers.add_parser(action, parents=[parent_parser])
        cmd.add_argument("id_or_alias")
        cmd.add_argument("--tab", default="default")
        for field in fields:
            cmd.add_argument(field, type=int if field == "index" else str)
        if action == "snapshot":
            cmd.add_argument("-i", "--interactive", action="store_true")
            cmd.add_argument("--selector", default=None)

    # Files subcommand
    files = subparsers.add_parser("files", parents=[parent_parser])
    files_subparsers = files.add_subparsers(dest="files_command", required=True)

    list_cmd = files_subparsers.add_parser("list", parents=[parent_parser])
    list_cmd.add_argument("id_or_alias")
    list_cmd.add_argument("path", nargs="?", default="/workspace")

    read = files_subparsers.add_parser("read", parents=[parent_parser])
    read.add_argument("id_or_alias")
    read.add_argument("path")

    write = files_subparsers.add_parser("write", parents=[parent_parser])
    write.add_argument("id_or_alias")
    write.add_argument("path")
    write.add_argument("--content", required=True)
    write.add_argument("--overwrite", action="store_true")

    upload = files_subparsers.add_parser("upload", parents=[parent_parser])
    upload.add_argument("id_or_alias")
    upload.add_argument("local_path")

    download = files_subparsers.add_parser("download", parents=[parent_parser])
    download.add_argument("id_or_alias")
    download.add_argument("path")
    download.add_argument("--output", default=None)

    rm = files_subparsers.add_parser("rm", parents=[parent_parser])
    rm.add_argument("id_or_alias")
    rm.add_argument("path")

    # State subcommand
    state = subparsers.add_parser("state", parents=[parent_parser])
    state_subparsers = state.add_subparsers(dest="state_command", required=True)

    state_export = state_subparsers.add_parser("export", parents=[parent_parser])
    state_export.add_argument("id_or_alias")
    state_export.add_argument("--output", default=None, help="Write state JSON to file (0600)")
    state_export.add_argument("--no-local-storage", action="store_true", default=False, dest="no_local_storage")

    state_import = state_subparsers.add_parser("import", parents=[parent_parser])
    state_import.add_argument("id_or_alias")
    state_import.add_argument("--input", required=True, help="JSON file containing session state")
    state_import.add_argument("--mode", default="merge", choices=["merge", "replace"])
    state_import.add_argument("--restore-url", default=None, dest="restore_url")
    state_import.add_argument("--no-local-storage", action="store_true", default=False, dest="no_local_storage")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    json_output = bool(getattr(args, "json_output", False))

    try:
        client = VergeClient(base_url=args.base_url, token=args.token)
    except VergeConfigError as exc:
        return _emit_error(str(exc), EXIT_CONFIG, json_output)

    try:
        result = _dispatch(client, args)
        force_json = args.command == "state" and args.state_command == "export" and not args.output
        _emit_result(result, json_output or force_json)
        return EXIT_OK
    except VergeConfigError as exc:
        return _emit_error(str(exc), EXIT_CONFIG, json_output)
    except VergeAuthError as exc:
        return _emit_error(str(exc), EXIT_AUTH, json_output)
    except VergeNotFoundError as exc:
        return _emit_error(str(exc), EXIT_NOT_FOUND, json_output)
    except VergeConflictError as exc:
        return _emit_error(str(exc), EXIT_CONFLICT, json_output)
    except VergeValidationError as exc:
        return _emit_error(str(exc), EXIT_VALIDATION, json_output)
    except VergeServerError as exc:
        return _emit_error(str(exc), EXIT_SERVER, json_output)
    finally:
        client.close()


def _dispatch(client: VergeClient, args: argparse.Namespace) -> Any:
    if args.command == "browser":
        if args.browser_command == "screenshot":
            result = client.get_browser_screenshot(
                args.id_or_alias,
                type=args.type,
                format=args.format,
                target_id=args.target_id,
            )
            if args.output:
                import base64
                data = base64.b64decode(result["data_base64"])
                with open(args.output, "wb") as f:
                    f.write(data)
                return {"output": args.output, **result}
            return result
        if args.browser_command == "actions":
            import json
            try:
                with open(args.input, "r") as f:
                    payload = json.load(f)
            except json.JSONDecodeError as exc:
                raise VergeConfigError(f"invalid JSON in actions file: {exc}")
            if not isinstance(payload, dict):
                raise VergeConfigError("actions payload must be a JSON object")
            return client.execute_browser_actions(
                args.id_or_alias,
                payload.get("actions", []),
                continue_on_error=payload.get("continue_on_error", False),
                screenshot_after=payload.get("screenshot_after", False),
            )
        fields = {"url", "ref", "text", "key", "target", "selector", "path", "index", "interactive", "tab"}
        payload = {key: value for key, value in vars(args).items() if key in fields and value is not None}
        return client.browser_command(args.id_or_alias, {"action": args.browser_command, **payload})

    if args.command == "files":
        if args.files_command == "list":
            return client.list_files(args.id_or_alias, args.path)
        if args.files_command == "read":
            result = client.read_file(args.id_or_alias, args.path)
            return result if bool(getattr(args, "json_output", False)) else result.get("content", "")
        if args.files_command == "write":
            return client.write_file(args.id_or_alias, args.path, args.content, overwrite=args.overwrite)
        if args.files_command == "upload":
            with open(args.local_path, "rb") as f:
                data = f.read()
            return client.upload_file(args.id_or_alias, args.local_path, data)
        if args.files_command == "download":
            result = client.download_file(args.id_or_alias, args.path)
            if args.output:
                with open(args.output, "wb") as f:
                    f.write(result["data"])
                return {"path": args.path, "output": args.output}
            import base64
            return {"path": args.path, "data_base64": base64.b64encode(result["data"]).decode()}
        if args.files_command == "rm":
            return client.delete_file(args.id_or_alias, args.path)
        raise VergeConfigError(f"unsupported files command: {args.files_command}")

    if args.command == "state":
        if args.state_command == "export":
            exported = client.export_state(args.id_or_alias, include_local_storage=not args.no_local_storage)
            if args.output:
                target = _write_secret_json_file(args.output, exported)
                return {
                    "output": str(target),
                    "browser_engine": exported.get("browser_engine"),
                    "cookies": len(exported.get("cookies") or []),
                    "origins": len(exported.get("origins") or []),
                    "urls": exported.get("urls") or [],
                }
            return exported
        if args.state_command == "import":
            state_payload = _load_state_file(args.input)
            return client.import_state(
                args.id_or_alias,
                state_payload,
                mode=args.mode,
                restore_url=args.restore_url,
                inject_local_storage=not args.no_local_storage,
            )
        raise VergeConfigError(f"unsupported state command: {args.state_command}")

    if args.command != "sandbox":
        raise VergeConfigError(f"unsupported command: {args.command}")

    if args.sandbox_command == "list":
        return client.list_sandboxes()
    if args.sandbox_command == "create":
        state_payload: dict[str, Any] | None = None
        if args.state_file:
            state_payload = _load_state_file(args.state_file)
        sandbox = client.create_sandbox(
            alias=args.alias,
            kind=args.kind,
            browser_engine=args.browser_engine,
            fingerprint_seed=args.fingerprint_seed,
            width=args.width,
            height=args.height,
            timezone=args.timezone,
            locale=args.locale,
            enable_gpu=args.enable_gpu,
            default_url=args.default_url,
            image=args.image,
            http_proxy=args.http_proxy,
            https_proxy=args.https_proxy,
            no_proxy=args.no_proxy,
        )
        if state_payload is not None:
            sandbox_id = str(sandbox["id"])
            try:
                if sandbox.get("status") == "STARTING":
                    sandbox = client.wait_for_sandbox_ready(sandbox_id)
                import_result = client.import_state(
                    sandbox_id,
                    state_payload,
                    mode=args.state_mode,
                    restore_url=args.restore_url,
                )
            except VergeError as exc:
                raise type(exc)(f"sandbox '{sandbox_id}' was created, but state import failed: {exc}") from exc
            return {**sandbox, "state_import": import_result}
        return sandbox
    if args.sandbox_command == "get":
        return client.get_sandbox(args.id_or_alias)
    if args.sandbox_command == "update":
        return client.update_sandbox(args.id_or_alias, alias=args.alias)
    if args.sandbox_command == "pause":
        return client.pause_sandbox(args.id_or_alias)
    if args.sandbox_command == "resume":
        return client.resume_sandbox(args.id_or_alias)
    if args.sandbox_command == "rm":
        return client.delete_sandbox(args.id_or_alias)
    if args.sandbox_command == "restart":
        return client.restart_browser(args.id_or_alias)
    if args.sandbox_command == "cdp":
        return client.get_cdp_info(args.id_or_alias, mode=args.mode, ttl_sec=args.ttl_sec)
    if args.sandbox_command == "session":
        return client.get_session_url(args.id_or_alias, mode=args.mode, ttl_sec=args.ttl_sec)
    raise VergeConfigError(f"unsupported sandbox command: {args.sandbox_command}")


def _is_valid_http_origin(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    parsed = urlparse(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return False
    try:
        _ = parsed.port
    except ValueError:
        return False
    return (
        parsed.username is None
        and parsed.password is None
        and parsed.path == ""
        and parsed.params == ""
        and parsed.query == ""
        and parsed.fragment == ""
    )


def _load_state_file(path: str) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except OSError as exc:
        raise VergeConfigError(f"state file is not readable: {path}") from exc
    except json.JSONDecodeError as exc:
        raise VergeConfigError(f"state file is not valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise VergeConfigError("state file must contain a JSON object")
    if "version" in payload and (isinstance(payload["version"], bool) or payload["version"] != 1):
        raise VergeConfigError("state file 'version' must be 1")
    if "cookies" in payload:
        cookies = payload["cookies"]
        if not isinstance(cookies, list):
            raise VergeConfigError("state file 'cookies' must be a list")
        for idx, cookie in enumerate(cookies):
            if not isinstance(cookie, dict):
                raise VergeConfigError(f"state file 'cookies[{idx}]' must be an object")
            if not isinstance(cookie.get("name"), str) or not cookie["name"]:
                raise VergeConfigError(f"state file 'cookies[{idx}].name' must be a non-empty string")
            if not isinstance(cookie.get("domain"), str) or not cookie["domain"]:
                raise VergeConfigError(f"state file 'cookies[{idx}].domain' must be a non-empty string")
            if "value" in cookie and not isinstance(cookie["value"], str):
                raise VergeConfigError(f"state file 'cookies[{idx}].value' must be a string")
    if "origins" in payload:
        origins = payload["origins"]
        if not isinstance(origins, list):
            raise VergeConfigError("state file 'origins' must be a list")
        for idx, origin_entry in enumerate(origins):
            if not isinstance(origin_entry, dict):
                raise VergeConfigError(f"state file 'origins[{idx}]' must be an object")
            if not _is_valid_http_origin(origin_entry.get("origin")):
                raise VergeConfigError(
                    f"state file 'origins[{idx}].origin' must be a valid http:// or https:// origin"
                )
            if "localStorage" in origin_entry:
                items = origin_entry["localStorage"]
                if not isinstance(items, list):
                    raise VergeConfigError(f"state file 'origins[{idx}].localStorage' must be a list")
                for item_idx, item in enumerate(items):
                    if not isinstance(item, dict):
                        raise VergeConfigError(
                            f"state file 'origins[{idx}].localStorage[{item_idx}]' must be an object"
                        )
                    if not isinstance(item.get("name"), str):
                        raise VergeConfigError(
                            f"state file 'origins[{idx}].localStorage[{item_idx}].name' must be a string"
                        )
                    if "value" in item and not isinstance(item["value"], str):
                        raise VergeConfigError(
                            f"state file 'origins[{idx}].localStorage[{item_idx}].value' must be a string"
                        )
    return payload


def _write_secret_json_file(path: str, payload: dict[str, Any]) -> Path:
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, ensure_ascii=True, indent=2) + "\n").encode("utf-8")
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(str(tmp_path), 0o600)
        os.replace(str(tmp_path), str(target))
    except Exception:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            tmp_path.unlink()
        raise
    return target


def _emit_result(result: Any, json_output: bool) -> None:
    if json_output:
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return
    print(_format_plain_text(result))


def _format_plain_text(value: Any, indent: int = 0) -> str:
    prefix = "  " * indent

    if value is None:
        return "null"
    if isinstance(value, str):
        return _format_string_value(value, indent)
    if isinstance(value, (bool, int, float)):
        return str(value)
    if isinstance(value, list):
        if not value:
            return f"{prefix}(empty)"
        rendered: list[str] = []
        for item in value:
            if _is_primitive(item):
                rendered.append(f"{prefix}- {_format_scalar(item)}")
                continue
            nested = _format_plain_text(item, indent + 1).splitlines()
            first = nested[0] if nested else ""
            rendered.append(f"{prefix}- {first}")
            rendered.extend(f"{prefix}  {line}" for line in nested[1:])
        return "\n".join(rendered)
    if isinstance(value, dict):
        if not value:
            return f"{prefix}(empty)"
        return "\n".join(_format_object_entry(key, child, indent) for key, child in value.items())
    return str(value)


def _format_object_entry(key: str, value: Any, indent: int) -> str:
    prefix = "  " * indent
    if _is_primitive(value):
        return f"{prefix}{key}: {_format_scalar(value)}"
    rendered = _format_plain_text(value, indent + 1)
    return f"{prefix}{key}:\n{rendered}"


def _format_string_value(value: str, indent: int) -> str:
    if "\n" not in value:
        return value
    prefix = "  " * indent
    rendered = "\n".join(f"{prefix}  {line}" for line in value.splitlines())
    return f"|\n{rendered}"


def _format_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=True) if "\n" in value else value
    return str(value)


def _is_primitive(value: Any) -> bool:
    return value is None or isinstance(value, (str, bool, int, float))


def _emit_error(message: str, code: int, json_output: bool) -> int:
    payload = {"ok": False, "error": message, "exit_code": code}
    if json_output:
        print(json.dumps(payload, ensure_ascii=True, indent=2), file=sys.stderr)
    else:
        print(message, file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
