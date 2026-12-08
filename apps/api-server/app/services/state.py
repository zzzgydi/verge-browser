from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
from datetime import datetime, timezone
import json
import logging
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError

from app.models.sandbox import BrowserEngine, SandboxRecord, SandboxStatus
from app.schemas.state import (
    MAX_STATE_COOKIES,
    MAX_STATE_ORIGINS,
    MAX_STATE_URLS,
    CookieItem,
    ImportStateRequest,
    ImportStateResponse,
    LocalStorageItem,
    OriginState,
    SessionState,
    extract_http_origin,
)
from app.services.browser import CdpClient, browser_service
from app.services.docker_adapter import docker_adapter

logger = logging.getLogger(__name__)

MAX_UNOPENED_ORIGINS = 10
_EMPTY_HTML_B64 = base64.b64encode(b"<!doctype html><html><body></body></html>").decode("ascii")
_READ_LOCAL_STORAGE_JS = """(() => {
  const items = [];
  for (let i = 0; i < window.localStorage.length; i += 1) {
    const key = window.localStorage.key(i);
    if (key !== null) {
      items.push({ name: key, value: window.localStorage.getItem(key) ?? "" });
    }
  }
  return { origin: window.location.origin, items };
})()"""


def _extract_origin(url: str) -> str | None:
    return extract_http_origin(url)


def _to_cdp_cookie(cookie: CookieItem) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": cookie.name,
        "value": cookie.value,
        "path": cookie.path or "/",
        "httpOnly": cookie.httpOnly,
        "secure": cookie.secure,
        "sameSite": cookie.sameSite,
    }
    if cookie.expires > 0:
        payload["expires"] = cookie.expires
    if cookie.partitionKey is not None:
        payload["partitionKey"] = cookie.partitionKey
    if cookie.domain.startswith("."):
        payload["domain"] = cookie.domain
    else:
        scheme = "https" if cookie.secure else "http"
        path = cookie.path if cookie.path.startswith("/") else f"/{cookie.path}"
        payload["url"] = f"{scheme}://{cookie.domain}{path}"
    return payload


def _from_cdp_cookie(raw: dict[str, Any]) -> CookieItem:
    raw_expires = raw.get("expires", -1)
    is_session = bool(raw.get("session", False))
    if is_session or raw_expires is None or float(raw_expires) <= 0:
        expires: float = -1
    else:
        expires = float(raw_expires)
    raw_partition = raw.get("partitionKey")
    partition_key = raw_partition if isinstance(raw_partition, (str, dict)) else None
    return CookieItem(
        name=str(raw.get("name", "")),
        value=str(raw.get("value", "")),
        domain=str(raw.get("domain", "")),
        path=str(raw.get("path") or "/"),
        expires=expires,
        httpOnly=bool(raw.get("httpOnly", False)),
        secure=bool(raw.get("secure", False)),
        sameSite=raw.get("sameSite"),
        partitionKey=partition_key,
    )


class StateCdpClient(CdpClient):
    async def navigate_with_empty_html(self, *, session_id: str, origin: str, timeout_sec: float = 10.0) -> None:
        if self._ws is None:
            raise RuntimeError("cdp client is not connected")
        expected_origin = extract_http_origin(origin)
        if not expected_origin:
            raise RuntimeError("invalid origin for cdp navigation")
        await self.call("Page.enable", {}, session_id=session_id)
        await self.call(
            "Fetch.enable",
            {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]},
            session_id=session_id,
        )
        self._counter += 1
        nav_id = self._counter
        await self._ws.send(
            json.dumps(
                {
                    "id": nav_id,
                    "method": "Page.navigate",
                    "params": {"url": f"{expected_origin}/"},
                    "sessionId": session_id,
                }
            )
        )
        nav_done = False
        main_doc_fulfilled = False
        load_done = False
        frame_id: str | None = None
        deadline = asyncio.get_running_loop().time() + timeout_sec
        while not (nav_done and main_doc_fulfilled and load_done):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise RuntimeError("cdp navigation timed out")
            raw_msg = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
            msg = json.loads(raw_msg)
            if msg.get("id") == nav_id:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "cdp navigation error"))
                result = msg.get("result") or {}
                if result.get("errorText"):
                    raise RuntimeError(str(result["errorText"]))
                if isinstance(result.get("frameId"), str):
                    frame_id = result["frameId"]
                nav_done = True
                continue
            if msg.get("sessionId") != session_id:
                continue
            method = msg.get("method")
            if method == "Fetch.requestPaused":
                params = msg.get("params") or {}
                request_id = params.get("requestId")
                resource_type = params.get("resourceType")
                req_url = (params.get("request") or {}).get("url", "")
                if request_id:
                    self._counter += 1
                    if extract_http_origin(req_url) == expected_origin and resource_type in {None, "Document"}:
                        main_doc_fulfilled = True
                        reply = {
                            "id": self._counter,
                            "method": "Fetch.fulfillRequest",
                            "params": {
                                "requestId": request_id,
                                "responseCode": 200,
                                "responseHeaders": [{"name": "Content-Type", "value": "text/html; charset=utf-8"}],
                                "body": _EMPTY_HTML_B64,
                            },
                            "sessionId": session_id,
                        }
                    else:
                        reply = {
                            "id": self._counter,
                            "method": "Fetch.failRequest",
                            "params": {"requestId": request_id, "errorReason": "Aborted"},
                            "sessionId": session_id,
                        }
                    await self._ws.send(json.dumps(reply))
            elif method in {"Page.domContentEventFired", "Page.loadEventFired"}:
                if main_doc_fulfilled:
                    load_done = True
            elif method == "Page.frameStoppedLoading":
                params = msg.get("params") or {}
                if main_doc_fulfilled and frame_id is not None and params.get("frameId") == frame_id:
                    load_done = True


class StateService:
    def _require_running(self, sandbox: SandboxRecord) -> str:
        if sandbox.status != SandboxStatus.RUNNING or not sandbox.container_id:
            raise HTTPException(status_code=409, detail="Sandbox is not running")
        return sandbox.container_id

    def _cdp_client(self, ws_url: str) -> StateCdpClient:
        return StateCdpClient(ws_url, timeout_sec=15.0)

    async def export_state(self, sandbox: SandboxRecord, *, include_local_storage: bool = True) -> SessionState:
        container_id = self._require_running(sandbox)
        if sandbox.browser_engine == BrowserEngine.CAMOUFOX:
            return await self._export_camoufox(sandbox, container_id, include_local_storage=include_local_storage)
        return await self._export_cdp(sandbox, include_local_storage=include_local_storage)

    async def import_state(self, sandbox: SandboxRecord, request: ImportStateRequest) -> ImportStateResponse:
        container_id = self._require_running(sandbox)
        if sandbox.browser_engine == BrowserEngine.CAMOUFOX:
            return await self._import_camoufox(container_id, request)
        return await self._import_cdp(sandbox, request)

    async def _export_camoufox(
        self,
        sandbox: SandboxRecord,
        container_id: str,
        *,
        include_local_storage: bool,
    ) -> SessionState:
        try:
            data = await asyncio.to_thread(
                docker_adapter.camoufox_control,
                container_id,
                {"action": "state_export", "params": {"include_local_storage": include_local_storage}},
                timeout=60,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        cookies: list[CookieItem] = []
        for raw_cookie in data.get("cookies") or []:
            if len(cookies) >= MAX_STATE_COOKIES:
                break
            if not isinstance(raw_cookie, dict):
                continue
            if not raw_cookie.get("name") or not raw_cookie.get("domain"):
                continue
            try:
                cookies.append(CookieItem.model_validate(raw_cookie))
            except ValidationError:
                logger.debug("skipped invalid cookie during camoufox state export")

        origins: list[OriginState] = []
        if include_local_storage:
            seen_origins: set[str] = set()
            for raw_origin in data.get("origins") or []:
                if len(origins) >= MAX_STATE_ORIGINS:
                    break
                if not isinstance(raw_origin, dict):
                    continue
                origin_url = _extract_origin(str(raw_origin.get("origin", "")))
                if not origin_url or origin_url in seen_origins:
                    continue
                items = [
                    LocalStorageItem(name=str(item["name"]), value=str(item.get("value", "")))
                    for item in (raw_origin.get("localStorage") or [])
                    if isinstance(item, dict) and "name" in item
                ]
                if items:
                    seen_origins.add(origin_url)
                    origins.append(OriginState(origin=origin_url, localStorage=items))

        urls = [
            str(u)
            for u in (data.get("urls") or [])
            if isinstance(u, str) and u.startswith(("http://", "https://"))
        ][:MAX_STATE_URLS]
        return SessionState(
            version=1,
            exported_at=datetime.now(timezone.utc),
            browser_engine=sandbox.browser_engine.value,
            urls=urls,
            cookies=cookies,
            origins=origins,
        )

    async def _import_camoufox(self, container_id: str, request: ImportStateRequest) -> ImportStateResponse:
        payload = {
            "action": "state_import",
            "params": {
                "cookies": [c.model_dump() for c in request.state.cookies],
                "origins": [o.model_dump() for o in request.state.origins],
                "mode": request.mode,
                "restore_url": request.restore_url,
                "inject_local_storage": request.inject_local_storage,
            },
        }
        try:
            data = await asyncio.to_thread(
                docker_adapter.camoufox_control,
                container_id,
                payload,
                timeout=60,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return ImportStateResponse.model_validate(data)

    async def _get_cdp_ws_url(self, sandbox: SandboxRecord) -> str:
        version = await browser_service.upstream_browser_version(sandbox)
        ws_url = version.get("webSocketDebuggerUrl")
        if not ws_url:
            raise HTTPException(status_code=502, detail="browser CDP endpoint unavailable")
        return str(ws_url)

    async def _export_cdp(self, sandbox: SandboxRecord, *, include_local_storage: bool) -> SessionState:
        ws_url = await self._get_cdp_ws_url(sandbox)
        try:
            async with self._cdp_client(ws_url) as cdp:
                cookies_res = await cdp.call("Storage.getCookies")
                cookies: list[CookieItem] = []
                for raw in cookies_res.get("cookies") or []:
                    if len(cookies) >= MAX_STATE_COOKIES:
                        break
                    if not isinstance(raw, dict) or not raw.get("name") or not raw.get("domain"):
                        continue
                    try:
                        cookies.append(_from_cdp_cookie(raw))
                    except (ValidationError, ValueError, TypeError):
                        logger.debug("skipped invalid cookie during CDP state export")

                targets_res = await cdp.call("Target.getTargets")
                page_targets = [
                    t
                    for t in (targets_res.get("targetInfos") or [])
                    if isinstance(t, dict)
                    and t.get("type") == "page"
                    and isinstance(t.get("url"), str)
                    and t["url"].startswith(("http://", "https://"))
                ]
                urls = [t["url"] for t in page_targets][:MAX_STATE_URLS]

                origins: list[OriginState] = []
                if include_local_storage:
                    seen_origins: set[str] = set()
                    for target in page_targets:
                        if len(origins) >= MAX_STATE_ORIGINS:
                            break
                        target_id = target.get("targetId")
                        if not target_id:
                            continue
                        session_id: str | None = None
                        try:
                            attached = await cdp.call(
                                "Target.attachToTarget",
                                {"targetId": target_id, "flatten": True},
                            )
                            session_id = attached.get("sessionId")
                            if not session_id:
                                continue
                            eval_res = await cdp.call(
                                "Runtime.evaluate",
                                {"expression": _READ_LOCAL_STORAGE_JS, "returnByValue": True},
                                session_id=session_id,
                            )
                            raw_val = (eval_res.get("result") or {}).get("value")
                            if not isinstance(raw_val, dict):
                                continue
                            actual_origin = _extract_origin(str(raw_val.get("origin", "")))
                            if not actual_origin or actual_origin in seen_origins:
                                continue
                            raw_items = raw_val.get("items")
                            if isinstance(raw_items, list) and raw_items:
                                items = [
                                    LocalStorageItem(name=str(item["name"]), value=str(item.get("value", "")))
                                    for item in raw_items
                                    if isinstance(item, dict) and "name" in item
                                ]
                                if items:
                                    seen_origins.add(actual_origin)
                                    origins.append(OriginState(origin=actual_origin, localStorage=items))
                        except Exception:
                            logger.debug("skipped localStorage export for target %s", target_id)
                        finally:
                            if session_id:
                                with suppress(Exception):
                                    await cdp.call("Target.detachFromTarget", {"sessionId": session_id})
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"CDP state export failed: {type(exc).__name__}") from exc

        return SessionState(
            version=1,
            exported_at=datetime.now(timezone.utc),
            browser_engine=sandbox.browser_engine.value,
            urls=urls,
            cookies=cookies,
            origins=origins,
        )

    async def _write_local_storage(
        self,
        cdp: StateCdpClient,
        *,
        session_id: str,
        expected_origin: str,
        items: list[LocalStorageItem],
    ) -> bool:
        encoded_origin = json.dumps(expected_origin)
        encoded_items = json.dumps([[item.name, item.value] for item in items])
        expression = (
            f"(() => {{ const expected = {encoded_origin}; "
            "if (window.location.origin !== expected) { return { ok: false }; } "
            f"const items = {encoded_items}; "
            "for (const [k, v] of items) { window.localStorage.setItem(k, v); } "
            "return { ok: true, count: items.length }; })()"
        )
        eval_res = await cdp.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True},
            session_id=session_id,
        )
        if eval_res.get("exceptionDetails"):
            raise RuntimeError("localStorage write failed")
        value = (eval_res.get("result") or {}).get("value")
        return isinstance(value, dict) and bool(value.get("ok"))

    async def _import_cdp(self, sandbox: SandboxRecord, request: ImportStateRequest) -> ImportStateResponse:
        ws_url = await self._get_cdp_ws_url(sandbox)
        cookies_imported = 0
        cookies_failed = 0
        origins_imported = 0
        origins_skipped = 0
        local_storage_items_imported = 0
        restored_url: str | None = None
        warnings: list[str] = []

        try:
            async with self._cdp_client(ws_url) as cdp:
                if request.mode == "replace":
                    await cdp.call("Storage.clearCookies")

                if request.state.cookies:
                    cdp_cookies = [_to_cdp_cookie(c) for c in request.state.cookies]
                    try:
                        await cdp.call("Storage.setCookies", {"cookies": cdp_cookies})
                        cookies_imported = len(cdp_cookies)
                    except Exception:
                        for cookie, cdp_cookie in zip(request.state.cookies, cdp_cookies):
                            try:
                                await cdp.call("Storage.setCookies", {"cookies": [cdp_cookie]})
                                cookies_imported += 1
                            except Exception:
                                cookies_failed += 1
                                warnings.append(
                                    f"failed to import cookie '{cookie.name}' for domain '{cookie.domain}'"
                                )

                if request.inject_local_storage and request.state.origins:
                    targets_res = await cdp.call("Target.getTargets")
                    open_targets: dict[str, str] = {}
                    for target in targets_res.get("targetInfos") or []:
                        if not isinstance(target, dict) or target.get("type") != "page":
                            continue
                        origin = _extract_origin(str(target.get("url", "")))
                        target_id = target.get("targetId")
                        if origin and target_id and origin not in open_targets:
                            open_targets[origin] = str(target_id)

                    unopened_count = 0
                    for origin_state in request.state.origins:
                        if not origin_state.localStorage:
                            continue
                        existing_target_id = open_targets.get(origin_state.origin)
                        if existing_target_id:
                            session_id: str | None = None
                            origin_matched = False
                            try:
                                attached = await cdp.call(
                                    "Target.attachToTarget",
                                    {"targetId": existing_target_id, "flatten": True},
                                )
                                session_id = attached["sessionId"]
                                origin_matched = await self._write_local_storage(
                                    cdp,
                                    session_id=session_id,
                                    expected_origin=origin_state.origin,
                                    items=origin_state.localStorage,
                                )
                                if origin_matched:
                                    origins_imported += 1
                                    local_storage_items_imported += len(origin_state.localStorage)
                            except Exception:
                                origins_skipped += 1
                                warnings.append(
                                    f"failed to inject localStorage for origin '{origin_state.origin}'"
                                )
                                origin_matched = True
                            finally:
                                if session_id:
                                    with suppress(Exception):
                                        await cdp.call("Target.detachFromTarget", {"sessionId": session_id})
                            if origin_matched:
                                continue

                        if unopened_count >= MAX_UNOPENED_ORIGINS:
                            origins_skipped += 1
                            warnings.append(
                                f"skipped localStorage for unopened origin '{origin_state.origin}': "
                                f"limit of {MAX_UNOPENED_ORIGINS} unopened origins reached"
                            )
                            continue

                        unopened_count += 1
                        temp_target_id: str | None = None
                        session_id = None
                        try:
                            created = await cdp.call("Target.createTarget", {"url": "about:blank"})
                            temp_target_id = str(created["targetId"])
                            attached = await cdp.call(
                                "Target.attachToTarget",
                                {"targetId": temp_target_id, "flatten": True},
                            )
                            session_id = attached["sessionId"]
                            await cdp.navigate_with_empty_html(
                                session_id=session_id,
                                origin=origin_state.origin,
                            )
                            wrote = await self._write_local_storage(
                                cdp,
                                session_id=session_id,
                                expected_origin=origin_state.origin,
                                items=origin_state.localStorage,
                            )
                            if not wrote:
                                raise RuntimeError("origin mismatch on temporary target")
                            origins_imported += 1
                            local_storage_items_imported += len(origin_state.localStorage)
                        except Exception:
                            origins_skipped += 1
                            warnings.append(
                                f"failed to inject localStorage for origin '{origin_state.origin}'"
                            )
                        finally:
                            if session_id:
                                with suppress(Exception):
                                    await cdp.call("Target.detachFromTarget", {"sessionId": session_id})
                            if temp_target_id:
                                with suppress(Exception):
                                    await cdp.call("Target.closeTarget", {"targetId": temp_target_id})

                if request.restore_url:
                    targets_res = await cdp.call("Target.getTargets")
                    page_target = next(
                        (
                            t
                            for t in (targets_res.get("targetInfos") or [])
                            if isinstance(t, dict) and t.get("type") == "page" and t.get("targetId")
                        ),
                        None,
                    )
                    if page_target is not None:
                        target_id = str(page_target["targetId"])
                    else:
                        created = await cdp.call("Target.createTarget", {"url": "about:blank"})
                        target_id = str(created["targetId"])
                    session_id = None
                    try:
                        attached = await cdp.call(
                            "Target.attachToTarget",
                            {"targetId": target_id, "flatten": True},
                        )
                        session_id = attached["sessionId"]
                        nav_res = await cdp.call(
                            "Page.navigate",
                            {"url": request.restore_url},
                            session_id=session_id,
                        )
                        if nav_res.get("errorText"):
                            warnings.append(f"failed to navigate to restore_url '{request.restore_url}'")
                        else:
                            restored_url = request.restore_url
                    except Exception:
                        warnings.append(f"failed to navigate to restore_url '{request.restore_url}'")
                    finally:
                        if session_id:
                            with suppress(Exception):
                                await cdp.call("Target.detachFromTarget", {"sessionId": session_id})
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"CDP state import failed: {type(exc).__name__}") from exc

        return ImportStateResponse(
            mode=request.mode,
            cookies_imported=cookies_imported,
            cookies_failed=cookies_failed,
            origins_imported=origins_imported,
            origins_skipped=origins_skipped,
            local_storage_items_imported=local_storage_items_imported,
            restored_url=restored_url,
            warnings=warnings,
        )


state_service = StateService()
