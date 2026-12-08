from datetime import datetime
import re
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator

from app.models.sandbox import BrowserEngine, SandboxKind, SandboxStatus

TIMEZONE_PATTERN = re.compile(r"^[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*$")
LOCALE_PATTERN = re.compile(
    r"^(?P<lang>[A-Za-z]{2,3})"
    r"(?:-(?P<script>[A-Za-z]{4}))?"
    r"(?:-(?P<region>[A-Za-z]{2}|[0-9]{3}))?$"
)
MAX_FINGERPRINT_SEED = 2_147_483_647


class CreateSandboxRequest(BaseModel):
    alias: str | None = Field(default=None, min_length=1, max_length=63)
    kind: SandboxKind = SandboxKind.XVFB_VNC
    browser_engine: BrowserEngine = BrowserEngine.CHROMIUM
    fingerprint_seed: int | None = None
    image: str | None = None
    default_url: str | None = None
    width: int = Field(default=1440, ge=320, le=7680)
    height: int = Field(default=900, ge=240, le=4320)
    timezone: str | None = None
    locale: str | None = None
    enable_gpu: bool = False
    http_proxy: str | None = None
    https_proxy: str | None = None
    no_proxy: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if len(value) > 64 or not TIMEZONE_PATTERN.fullmatch(value) or ".." in value:
            raise ValueError("Invalid IANA timezone; expected a value like Asia/Shanghai or America/New_York")
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
            raise ValueError(f"Unknown IANA timezone '{value}'") from exc
        return value

    @field_validator("locale")
    @classmethod
    def validate_locale(cls, value: str | None) -> str | None:
        if value is None:
            return None
        match = LOCALE_PATTERN.fullmatch(value)
        if not match:
            raise ValueError("Invalid locale; expected a BCP-47 tag like en-US, zh-CN, or zh-Hans-CN")
        parts = [match.group("lang").lower()]
        if match.group("script"):
            parts.append(match.group("script").title())
        if match.group("region"):
            parts.append(match.group("region").upper())
        return "-".join(parts)

    @field_validator("fingerprint_seed", mode="before")
    @classmethod
    def validate_fingerprint_seed(cls, value: Any) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("fingerprint_seed must be a positive 32-bit integer")
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped.isdigit():
                raise ValueError("fingerprint_seed must be a positive 32-bit integer")
            seed = int(stripped)
        elif isinstance(value, int):
            seed = value
        else:
            raise ValueError("fingerprint_seed must be a positive 32-bit integer")
        if not 1 <= seed <= MAX_FINGERPRINT_SEED:
            raise ValueError(f"fingerprint_seed must be between 1 and {MAX_FINGERPRINT_SEED}")
        return seed

    @model_validator(mode="after")
    def validate_engine(self) -> "CreateSandboxRequest":
        if self.fingerprint_seed is not None and self.browser_engine != BrowserEngine.FINGERPRINT_CHROMIUM:
            raise ValueError("fingerprint_seed is only supported for fingerprint-chromium")
        if self.browser_engine == BrowserEngine.CAMOUFOX:
            if self.kind != SandboxKind.XVFB_VNC or self.enable_gpu or self.image:
                raise ValueError("Camoufox requires xvfb_vnc, GPU disabled and a server-configured image")
            if self.http_proxy or self.https_proxy or self.no_proxy:
                raise ValueError("Camoufox proxy configuration is not supported yet")
        if self.browser_engine == BrowserEngine.CLOAKBROWSER:
            if self.enable_gpu:
                raise ValueError("CloakBrowser currently requires GPU disabled")
            if self.image is not None:
                raise ValueError("Configure the CloakBrowser image on the server, not per sandbox")
            if any("@" in value for value in (self.http_proxy or "", self.https_proxy or "")):
                raise ValueError("Authenticated proxies are not supported for CloakBrowser yet")
        return self


class BrowserEngineAvailability(BaseModel):
    browser_engine: BrowserEngine
    available: bool
    reason: str | None = None
    kinds: list[SandboxKind]
    automation: Literal["cdp", "commands"] = "cdp"


class UpdateSandboxRequest(BaseModel):
    alias: str | None = Field(default=None, min_length=1, max_length=63)
    metadata: dict[str, Any] | None = None


class ViewportInfo(BaseModel):
    width: int
    height: int


class BrowserViewportRect(BaseModel):
    x: int
    y: int
    width: int
    height: int


class ActiveWindowInfo(BaseModel):
    window_id: str | None = None
    x: int
    y: int
    title: str


class BrowserRuntimeInfo(BaseModel):
    browser_version: str | None = None
    protocol_version: str | None = None
    web_socket_debugger_url_present: bool = False
    viewport: ViewportInfo
    window_viewport: BrowserViewportRect | None = None
    page_viewport: BrowserViewportRect | None = None
    active_window: ActiveWindowInfo | None = None


class SandboxResponse(BaseModel):
    id: str
    alias: str | None = None
    kind: SandboxKind
    browser_engine: BrowserEngine = BrowserEngine.CHROMIUM
    fingerprint_seed: int | None = None
    status: SandboxStatus
    created_at: datetime
    updated_at: datetime
    last_active_at: datetime
    width: int
    height: int
    timezone: str | None = None
    locale: str | None = None
    enable_gpu: bool = False
    http_proxy: str | None = None
    https_proxy: str | None = None
    no_proxy: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    browser: BrowserRuntimeInfo
    container_id: str | None = None


class RestartBrowserRequest(BaseModel):
    level: Literal["hard"] = "hard"


class CreateSessionTicketRequest(BaseModel):
    mode: Literal["one_time", "reusable", "permanent"] = "one_time"
    ttl_sec: int | None = Field(default=None, ge=1, le=86400)


class CreateSessionTicketResponse(BaseModel):
    ticket: str
    session_url: str
    mode: Literal["one_time", "reusable", "permanent"]
    ttl_sec: int | None
    expires_at: datetime | None


class CreateCdpTicketRequest(BaseModel):
    mode: Literal["one_time", "reusable", "permanent"] = "reusable"
    ttl_sec: int | None = Field(default=None, ge=1, le=86400)


class CreateCdpTicketResponse(BaseModel):
    ticket: str
    cdp_url: str
    mode: Literal["one_time", "reusable", "permanent"]
    ttl_sec: int | None
    expires_at: datetime | None
