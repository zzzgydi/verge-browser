from __future__ import annotations

import inspect
from typing import Any, Callable

import websockets


def connect_internal_ws(uri: str, *, connect_fn: Callable[..., Any] | None = None, **kwargs: Any):
    """Connect to an internal container WebSocket without using process proxy env vars.

    websockets 15+ auto-detects proxy env vars unless proxy=None is passed,
    while websockets 14 does not accept a proxy keyword argument.
    """
    target_connect = connect_fn or websockets.connect
    if "proxy" not in kwargs:
        try:
            params = inspect.signature(target_connect).parameters
        except (TypeError, ValueError):
            params = {}
        if "proxy" in params:
            kwargs["proxy"] = None
    return target_connect(uri, **kwargs)
