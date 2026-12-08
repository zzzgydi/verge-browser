from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_STATE_COOKIES = 5000
MAX_STATE_ORIGINS = 200
MAX_STATE_URLS = 200

_SAMESITE_MAP: dict[str, Literal["Strict", "Lax", "None"]] = {
    "": "Lax",
    "unspecified": "Lax",
    "lax": "Lax",
    "strict": "Strict",
    "none": "None",
    "no_restriction": "None",
}


def _normalize_hostname(hostname: str) -> str:
    if ":" in hostname:
        inner = hostname.strip("[]").lower()
        return f"[{inner}]"
    try:
        return hostname.lower().encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("invalid hostname in URL") from exc


def extract_http_origin(url: str) -> str | None:
    if not url or not isinstance(url, str):
        return None
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    try:
        port = parsed.port
        host = _normalize_hostname(parsed.hostname)
    except ValueError:
        return None
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    if port is not None:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def _validate_http_url(value: str, *, origin_only: bool) -> str:
    parsed = urlparse(value)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid port in URL") from exc
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        if origin_only:
            raise ValueError("origin must be a valid http:// or https:// origin")
        raise ValueError("restore_url must be a valid http:// or https:// URL")
    host = _normalize_hostname(parsed.hostname)
    if origin_only:
        if (
            parsed.username is not None
            or parsed.password is not None
            or parsed.path != ""
            or parsed.params != ""
            or parsed.query != ""
            or parsed.fragment != ""
        ):
            raise ValueError("origin must be a valid http:// or https:// origin")
        if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
            port = None
        if port is not None:
            return f"{scheme}://{host}:{port}"
        return f"{scheme}://{host}"
    return value


class CookieItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1)
    value: str = ""
    domain: str = Field(min_length=1)
    path: str = "/"
    expires: float = -1
    httpOnly: bool = False
    secure: bool = False
    sameSite: Literal["Strict", "Lax", "None"] = "Lax"
    partitionKey: str | dict[str, Any] | None = None

    @field_validator("sameSite", mode="before")
    @classmethod
    def normalize_same_site(cls, value: Any) -> Literal["Strict", "Lax", "None"]:
        if value is None:
            return "Lax"
        if not isinstance(value, str):
            raise ValueError("sameSite must be Strict, Lax, or None")
        normalized = _SAMESITE_MAP.get(value.strip().lower())
        if normalized is None:
            raise ValueError("sameSite must be Strict, Lax, or None")
        return normalized


class LocalStorageItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    value: str


class OriginState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    origin: str
    localStorage: list[LocalStorageItem] = Field(default_factory=list)

    @field_validator("origin")
    @classmethod
    def validate_origin(cls, value: str) -> str:
        return _validate_http_url(value, origin_only=True)


class SessionState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: Literal[1] = 1
    exported_at: datetime | None = None
    browser_engine: str | None = None
    urls: list[str] = Field(default_factory=list, max_length=MAX_STATE_URLS)
    cookies: list[CookieItem] = Field(default_factory=list, max_length=MAX_STATE_COOKIES)
    origins: list[OriginState] = Field(default_factory=list, max_length=MAX_STATE_ORIGINS)


class ImportStateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: SessionState
    mode: Literal["merge", "replace"] = "merge"
    restore_url: str | None = None
    inject_local_storage: bool = True

    @field_validator("restore_url")
    @classmethod
    def validate_restore_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_http_url(value, origin_only=False)


class ImportStateResponse(BaseModel):
    mode: Literal["merge", "replace"]
    cookies_imported: int = 0
    cookies_failed: int = 0
    origins_imported: int = 0
    origins_skipped: int = 0
    local_storage_items_imported: int = 0
    restored_url: str | None = None
    warnings: list[str] = Field(default_factory=list)
