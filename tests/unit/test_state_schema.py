from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.schemas.state import (
    CookieItem,
    ImportStateRequest,
    ImportStateResponse,
    LocalStorageItem,
    OriginState,
    SessionState,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("strict", "Strict"),
        ("Strict", "Strict"),
        ("STRICT", "Strict"),
        ("lax", "Lax"),
        ("Lax", "Lax"),
        ("none", "None"),
        ("None", "None"),
        ("no_restriction", "None"),
        ("NO_RESTRICTION", "None"),
        (None, "Lax"),
        ("", "Lax"),
        ("unspecified", "Lax"),
        ("UNSPECIFIED", "Lax"),
    ],
)
def test_cookie_samesite_normalization(raw, expected: str) -> None:
    cookie = CookieItem(name="sid", value="v", domain=".example.com", sameSite=raw)
    assert cookie.sameSite == expected


def test_cookie_rejects_invalid_samesite_without_leaking_value() -> None:
    with pytest.raises(ValidationError) as exc_info:
        CookieItem(name="sid", value="SECRET_SENTINEL_123", domain=".example.com", sameSite="weird_mode")
    assert "SECRET_SENTINEL_123" not in str(exc_info.value)


def test_cookie_preserves_partition_key_and_ignores_other_extra_fields() -> None:
    cookie_str = CookieItem.model_validate(
        {
            "name": "sid",
            "value": "abc",
            "domain": ".example.com",
            "partitionKey": "https://example.com",
            "priority": "High",
            "size": 10,
        }
    )
    assert cookie_str.name == "sid"
    assert cookie_str.expires == -1
    assert cookie_str.partitionKey == "https://example.com"
    assert not hasattr(cookie_str, "priority")

    cookie_dict = CookieItem.model_validate(
        {
            "name": "chips",
            "value": "xyz",
            "domain": ".example.com",
            "partitionKey": {"topLevelSite": "https://top.example", "hasCrossSiteAncestor": False},
        }
    )
    assert cookie_dict.partitionKey == {"topLevelSite": "https://top.example", "hasCrossSiteAncestor": False}


@pytest.mark.parametrize(
    ("raw_origin", "expected"),
    [
        ("https://example.com", "https://example.com"),
        ("http://localhost:3000", "http://localhost:3000"),
        ("https://sub.example.com:8443", "https://sub.example.com:8443"),
        ("HTTPS://EXAMPLE.COM:443", "https://example.com"),
        ("HTTP://EXAMPLE.COM:80", "http://example.com"),
        ("https://例子.测试:443", "https://xn--fsqu00a.xn--0zwm56d"),
        ("http://[::1]:80", "http://[::1]"),
        ("https://[::1]:8443", "https://[::1]:8443"),
    ],
)
def test_origin_state_normalizes_valid_http_origins(raw_origin: str, expected: str) -> None:
    state = OriginState(origin=raw_origin, localStorage=[LocalStorageItem(name="k", value="v")])
    assert state.origin == expected


@pytest.mark.parametrize(
    "bad_origin",
    [
        "javascript:alert(1)",
        "file:///etc/passwd",
        "chrome://settings",
        "about:blank",
        "https://example.com/path",
        "https://example.com?q=1",
        "https://example.com#hash",
        "https://user:pass@example.com",
    ],
)
def test_origin_state_rejects_invalid_origins(bad_origin: str) -> None:
    with pytest.raises(ValidationError):
        OriginState(origin=bad_origin, localStorage=[])


def test_session_state_limits() -> None:
    with pytest.raises(ValidationError):
        SessionState(version=2)  # type: ignore[arg-type]

    cookies = [CookieItem(name=f"c{i}", value="v", domain=".example.com") for i in range(5001)]
    with pytest.raises(ValidationError):
        SessionState(cookies=cookies)

    origins = [OriginState(origin=f"https://s{i}.example.com", localStorage=[]) for i in range(201)]
    with pytest.raises(ValidationError):
        SessionState(origins=origins)

    urls = [f"https://u{i}.example.com/" for i in range(201)]
    with pytest.raises(ValidationError):
        SessionState(urls=urls)


def test_import_state_request_forbids_extra_and_validates_restore_url() -> None:
    req = ImportStateRequest(
        state=SessionState(),
        mode="replace",
        restore_url="https://example.com/app?tab=1",
        inject_local_storage=False,
    )
    assert req.mode == "replace"
    assert req.restore_url == "https://example.com/app?tab=1"

    with pytest.raises(ValidationError):
        ImportStateRequest.model_validate({"state": {}, "unknown_field": 1})

    for bad_url in ("javascript:alert(1)", "file:///tmp/x", "chrome://version", "data:text/html,hi"):
        with pytest.raises(ValidationError):
            ImportStateRequest(state=SessionState(), restore_url=bad_url)


def test_import_state_response_has_no_secret_fields() -> None:
    resp = ImportStateResponse(mode="merge", cookies_imported=2, warnings=["failed to import cookie 'a' for domain '.x.com'"])
    dumped = resp.model_dump()
    assert set(dumped.keys()) == {
        "mode",
        "cookies_imported",
        "cookies_failed",
        "origins_imported",
        "origins_skipped",
        "local_storage_items_imported",
        "restored_url",
        "warnings",
    }
