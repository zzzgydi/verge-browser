import {
  VergeAuthError,
  VergeConflictError,
  VergeConfigError,
  VergeNotFoundError,
  VergeServerError,
  VergeValidationError,
} from './errors.js';

export type JsonPrimitive = boolean | number | string | null;
export type JsonValue = JsonPrimitive | JsonValue[] | { [key: string]: JsonValue };
export type JsonObject = { [key: string]: JsonValue };
export type SandboxStatus = 'STARTING' | 'RUNNING' | 'STOPPED' | 'FAILED' | 'DEGRADED';
export type SandboxKind = 'xvfb_vnc' | 'xpra';
export type BrowserEngine = 'chromium' | 'cloakbrowser' | 'camoufox' | 'fingerprint-chromium';
export type AccessTicketMode = 'one_time' | 'reusable' | 'permanent';
export type CookieSameSite = 'Strict' | 'Lax' | 'None';
export type StateImportMode = 'merge' | 'replace';
export type ScreenshotFormat = 'png' | 'jpeg' | 'webp';
export type ScreenshotType = 'window' | 'page';
export type MouseButton = 'left' | 'middle' | 'right';
export type BrowserActionType =
  | 'MOVE_TO'
  | 'CLICK'
  | 'DOUBLE_CLICK'
  | 'RIGHT_CLICK'
  | 'MOUSE_DOWN'
  | 'MOUSE_UP'
  | 'DRAG_TO'
  | 'SCROLL'
  | 'TYPE_TEXT'
  | 'KEY_PRESS'
  | 'HOTKEY'
  | 'WAIT';

export interface ViewportInfo {
  width: number;
  height: number;
}

export interface BrowserInfo {
  browser_version?: string | null;
  protocol_version?: string | null;
  web_socket_debugger_url_present: boolean;
  viewport: ViewportInfo;
  window_viewport?: BrowserViewportRect | null;
  page_viewport?: BrowserViewportRect | null;
  active_window?: ActiveWindowInfo | null;
}

export interface SandboxResponse {
  id: string;
  alias?: string | null;
  kind: SandboxKind;
  browser_engine: BrowserEngine;
  fingerprint_seed?: number | null;
  status: SandboxStatus;
  created_at: string;
  updated_at: string;
  last_active_at: string;
  width: number;
  height: number;
  timezone?: string | null;
  locale?: string | null;
  enable_gpu: boolean;
  http_proxy?: string | null;
  https_proxy?: string | null;
  no_proxy?: string | null;
  metadata: JsonObject;
  browser: BrowserInfo;
  container_id?: string | null;
}

export interface SessionTicketResponse {
  ticket: string;
  session_url: string;
  mode: AccessTicketMode;
  ttl_sec: number | null;
  expires_at: string | null;
}

export interface CdpInfoResponse {
  ticket: string;
  cdp_url: string;
  mode: AccessTicketMode;
  ttl_sec: number | null;
  expires_at: string | null;
}

export interface CreateSandboxPayload {
  alias?: string;
  kind?: SandboxKind;
  browser_engine?: BrowserEngine;
  fingerprint_seed?: number;
  width?: number;
  height?: number;
  timezone?: string;
  locale?: string;
  enable_gpu?: boolean;
  default_url?: string;
  image?: string;
  http_proxy?: string;
  https_proxy?: string;
  no_proxy?: string;
  metadata?: JsonObject;
}

export interface UpdateSandboxPayload {
  alias?: string;
  metadata?: JsonObject;
}

export interface RequestErrorBody {
  code?: unknown;
  message?: unknown;
  data?: unknown;
}

export interface ApiEnvelope<T> {
  code: number;
  message: string;
  data: T | null;
}

export interface FetchLike {
  (input: string, init?: RequestInit): Promise<Response>;
}

export interface VergeClientOptions {
  baseUrl?: string;
  token?: string;
  fetchImpl?: FetchLike;
}

export interface SessionUrlResponse {
  sandbox_id: string;
  alias?: string | null;
  ticket: string;
  url: string;
  expires_at: string | null;
  mode: AccessTicketMode;
  ttl_sec: number | null;
}

export interface BrowserViewportRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface ActiveWindowInfo {
  window_id: string | null;
  x: number;
  y: number;
  title: string;
}

export interface BrowserInfoResponse {
  browser_version?: string | null;
  protocol_version?: string | null;
  web_socket_debugger_url_present: boolean;
  viewport: ViewportInfo;
  window_viewport: BrowserViewportRect;
  page_viewport: BrowserViewportRect;
  active_window: ActiveWindowInfo | null;
}

export interface BrowserViewportResponse {
  window_viewport: BrowserViewportRect;
  page_viewport: BrowserViewportRect;
  active_window: ActiveWindowInfo | null;
}

export interface ScreenshotMetadata {
  width: number;
  height: number;
  page_viewport: BrowserViewportRect;
  window_viewport: BrowserViewportRect;
  window_id?: string | null;
}

export interface ScreenshotResponse {
  type: ScreenshotType;
  format: ScreenshotFormat;
  media_type: string;
  metadata: ScreenshotMetadata;
  data_base64: string;
}

export interface BrowserAction {
  type: BrowserActionType;
  x?: number;
  y?: number;
  button?: MouseButton;
  text?: string;
  key?: string;
  keys?: string[];
  duration_ms?: number;
  delta_x?: number;
  delta_y?: number;
}

export interface BrowserActionsPayload {
  actions: BrowserAction[];
  continue_on_error?: boolean;
  screenshot_after?: boolean;
}

export interface BrowserActionsResponse {
  ok: boolean;
  executed: number;
  screenshot_after: boolean;
  errors: string[];
  screenshot?: ScreenshotResponse | null;
}

export interface RestartBrowserPayload {
  level?: 'hard';
}

export interface RestartBrowserResponse {
  ok: boolean;
  level: 'hard';
}

export interface FileEntry {
  name: string;
  path: string;
  size: number;
  is_dir: boolean;
  modified_at: string;
}

export interface ReadFileResponse {
  path: string;
  content: string;
}

export interface WriteFilePayload {
  path: string;
  content: string;
  overwrite?: boolean;
}

export interface WriteFileResponse {
  path: string;
}

export interface UploadFilePayload {
  filename: string;
  data: Blob | ArrayBuffer | ArrayBufferView;
}

export interface UploadFileResponse {
  path: string;
}

export interface DownloadFileResponse {
  path: string;
  data: Uint8Array;
  contentType: string | null;
}

export interface CookieItem {
  name: string;
  value: string;
  domain: string;
  path?: string;
  expires?: number;
  httpOnly?: boolean;
  secure?: boolean;
  sameSite?: CookieSameSite;
  partitionKey?: string | Record<string, unknown> | null;
}

export interface LocalStorageItem {
  name: string;
  value: string;
}

export interface OriginState {
  origin: string;
  localStorage: LocalStorageItem[];
}

export interface SessionState {
  version?: 1;
  exported_at?: string | null;
  browser_engine?: string | null;
  urls?: string[];
  cookies: CookieItem[];
  origins?: OriginState[];
}

export interface ImportStateOptions {
  mode?: StateImportMode;
  restore_url?: string;
  inject_local_storage?: boolean;
}

export interface ImportStateResponse {
  mode: StateImportMode;
  cookies_imported: number;
  cookies_failed: number;
  origins_imported: number;
  origins_skipped: number;
  local_storage_items_imported: number;
  restored_url: string | null;
  warnings: string[];
}

export interface WaitForSandboxReadyOptions {
  timeoutMs?: number;
  pollIntervalMs?: number;
}

interface RequestOptions {
  body?: BodyInit | object;
  headers?: HeadersInit;
  query?: Record<string, string | number | boolean | undefined>;
  signal?: AbortSignal;
}

function toBinaryPayload(data: Blob | ArrayBuffer | ArrayBufferView): BlobPart {
  if (data instanceof Blob) return data;
  if (ArrayBuffer.isView(data)) {
    return new Uint8Array(data.buffer, data.byteOffset, data.byteLength).slice();
  }
  return new Uint8Array(data);
}

export class VergeClient {
  private readonly baseUrl: string;
  private readonly token: string;
  private readonly fetchImpl: FetchLike;

  constructor(options: VergeClientOptions = {}) {
    this.baseUrl = (options.baseUrl ?? process.env.VERGE_BROWSER_URL ?? 'http://127.0.0.1:8000').replace(/\/$/, '');
    const token = options.token ?? process.env.VERGE_BROWSER_TOKEN;
    if (!token) {
      throw new VergeConfigError('missing token; set VERGE_BROWSER_TOKEN or pass --token');
    }
    this.token = token;
    this.fetchImpl = options.fetchImpl ?? fetch;
  }

  listSandboxes(): Promise<SandboxResponse[]> {
    return this.requestJson<SandboxResponse[]>('GET', '/sandbox');
  }

  createSandbox(payload: CreateSandboxPayload = {}): Promise<SandboxResponse> {
    return this.requestJson<SandboxResponse>('POST', '/sandbox', {
      body: {
        kind: payload.kind ?? 'xvfb_vnc',
        ...payload,
      },
    });
  }

  getSandbox(idOrAlias: string, options: { signal?: AbortSignal } = {}): Promise<SandboxResponse> {
    return this.requestJson<SandboxResponse>('GET', `/sandbox/${encodeURIComponent(idOrAlias)}`, {
      ...(options.signal !== undefined ? { signal: options.signal } : {}),
    });
  }

  updateSandbox(idOrAlias: string, payload: UpdateSandboxPayload): Promise<SandboxResponse> {
    return this.requestJson<SandboxResponse>('PATCH', `/sandbox/${encodeURIComponent(idOrAlias)}`, { body: payload });
  }

  async deleteSandbox(idOrAlias: string): Promise<{ ok: true }> {
    await this.requestJson<{ ok: boolean }>('DELETE', `/sandbox/${encodeURIComponent(idOrAlias)}`);
    return { ok: true };
  }

  pauseSandbox(idOrAlias: string): Promise<{ ok: boolean }> {
    return this.requestJson<{ ok: boolean }>('POST', `/sandbox/${encodeURIComponent(idOrAlias)}/pause`);
  }

  resumeSandbox(idOrAlias: string): Promise<{ ok: boolean }> {
    return this.requestJson<{ ok: boolean }>('POST', `/sandbox/${encodeURIComponent(idOrAlias)}/resume`);
  }

  restartBrowser(idOrAlias: string, payload: RestartBrowserPayload = {}): Promise<RestartBrowserResponse> {
    return this.requestJson<RestartBrowserResponse>('POST', `/sandbox/${encodeURIComponent(idOrAlias)}/browser/restart`, {
      body: { level: payload.level ?? 'hard' },
    });
  }

  browserCommand(idOrAlias: string, payload: JsonObject): Promise<JsonObject> {
    return this.requestJson<JsonObject>('POST', `/sandbox/${encodeURIComponent(idOrAlias)}/browser/command`, { body: payload });
  }

  exportState(
    idOrAlias: string,
    options: { include_local_storage?: boolean } = {},
  ): Promise<SessionState> {
    return this.requestJson<SessionState>('GET', `/sandbox/${encodeURIComponent(idOrAlias)}/state`, {
      query: {
        include_local_storage: options.include_local_storage ?? true,
      },
    });
  }

  importState(
    idOrAlias: string,
    state: SessionState,
    options: ImportStateOptions = {},
  ): Promise<ImportStateResponse> {
    return this.requestJson<ImportStateResponse>('POST', `/sandbox/${encodeURIComponent(idOrAlias)}/state`, {
      body: {
        state,
        mode: options.mode ?? 'merge',
        inject_local_storage: options.inject_local_storage ?? true,
        ...(options.restore_url !== undefined ? { restore_url: options.restore_url } : {}),
      },
    });
  }

  async waitForSandboxReady(
    idOrAlias: string,
    options: WaitForSandboxReadyOptions = {},
  ): Promise<SandboxResponse> {
    const timeoutMs = options.timeoutMs ?? 60_000;
    const pollIntervalMs = options.pollIntervalMs ?? 1_000;
    const deadline = Date.now() + timeoutMs;
    while (true) {
      const remainingBefore = deadline - Date.now();
      if (remainingBefore <= 0) {
        throw new VergeServerError(`timed out waiting for sandbox '${idOrAlias}' to become ready`);
      }
      let sandbox: SandboxResponse;
      try {
        sandbox = await this.getSandbox(idOrAlias, {
          signal: AbortSignal.timeout(remainingBefore),
        });
      } catch (error) {
        if (error instanceof Error && (error.name === 'TimeoutError' || error.name === 'AbortError')) {
          throw new VergeServerError(`timed out waiting for sandbox '${idOrAlias}' to become ready`);
        }
        throw error;
      }
      if (sandbox.status === 'RUNNING') {
        return sandbox;
      }
      if (sandbox.status === 'FAILED' || sandbox.status === 'DEGRADED' || sandbox.status === 'STOPPED') {
        throw new VergeConflictError(`sandbox entered status ${sandbox.status} while waiting to become ready`);
      }
      const remaining = deadline - Date.now();
      if (remaining <= 0) {
        throw new VergeServerError(`timed out waiting for sandbox '${idOrAlias}' to become ready`);
      }
      await new Promise((resolve) => setTimeout(resolve, Math.min(pollIntervalMs, remaining)));
    }
  }

  getBrowserInfo(idOrAlias: string): Promise<BrowserInfoResponse> {
    return this.getSandbox(idOrAlias).then((sandbox) => sandbox.browser as BrowserInfoResponse);
  }

  getBrowserViewport(idOrAlias: string): Promise<BrowserViewportResponse> {
    return this.getSandbox(idOrAlias).then((sandbox) => ({
      window_viewport: sandbox.browser.window_viewport ?? { x: 0, y: 0, width: sandbox.width, height: sandbox.height },
      page_viewport: sandbox.browser.page_viewport ?? { x: 0, y: 0, width: sandbox.width, height: sandbox.height },
      active_window: sandbox.browser.active_window ?? null,
    }));
  }

  getBrowserScreenshot(
    idOrAlias: string,
    options: { type?: ScreenshotType; format?: ScreenshotFormat; target_id?: string; quality?: number } = {},
  ): Promise<ScreenshotResponse> {
    return this.requestJson<ScreenshotResponse>('POST', `/sandbox/${encodeURIComponent(idOrAlias)}/browser/screenshot`, {
      body: {
        ...(options.type ? { type: options.type } : {}),
        ...(options.format ? { format: options.format } : {}),
        ...(options.target_id ? { target_id: options.target_id } : {}),
        ...(options.quality !== undefined ? { quality: options.quality } : {}),
      }
    });
  }

  executeBrowserActions(idOrAlias: string, payload: BrowserActionsPayload): Promise<BrowserActionsResponse> {
    return this.requestJson<BrowserActionsResponse>('POST', `/sandbox/${encodeURIComponent(idOrAlias)}/browser/actions`, { body: payload });
  }

  getCdpInfo(idOrAlias: string, payload: { mode?: AccessTicketMode; ttl_sec?: number } = {}): Promise<CdpInfoResponse> {
    return this.requestJson<CdpInfoResponse>('POST', `/sandbox/${encodeURIComponent(idOrAlias)}/cdp/apply`, {
      body: {
        mode: payload.mode ?? 'reusable',
        ...(payload.ttl_sec !== undefined ? { ttl_sec: payload.ttl_sec } : {}),
      },
    });
  }

  createSessionTicket(idOrAlias: string, payload: { mode?: AccessTicketMode; ttl_sec?: number } = {}): Promise<SessionTicketResponse> {
    return this.requestJson<SessionTicketResponse>('POST', `/sandbox/${encodeURIComponent(idOrAlias)}/session/apply`, {
      body: {
        mode: payload.mode ?? 'one_time',
        ...(payload.ttl_sec !== undefined ? { ttl_sec: payload.ttl_sec } : {}),
      },
    });
  }

  async getSessionUrl(idOrAlias: string, options: { mode?: AccessTicketMode; ttl_sec?: number } = {}): Promise<SessionUrlResponse> {
    const sandbox = await this.getSandbox(idOrAlias);
    const ticket = await this.createSessionTicket(String(sandbox.id), {
      mode: options.mode ?? 'one_time',
      ...(options.ttl_sec !== undefined ? { ttl_sec: options.ttl_sec } : {}),
    });
    return {
      sandbox_id: sandbox.id,
      ...(sandbox.alias !== undefined ? { alias: sandbox.alias } : {}),
      ticket: ticket.ticket,
      url: ticket.session_url,
      expires_at: ticket.expires_at,
      mode: ticket.mode,
      ttl_sec: ticket.ttl_sec,
    };
  }

  listFiles(idOrAlias: string, path = '/workspace'): Promise<FileEntry[]> {
    return this.requestJson<FileEntry[]>('GET', `/sandbox/${encodeURIComponent(idOrAlias)}/files/list`, {
      query: { path },
    });
  }

  readFile(idOrAlias: string, path: string): Promise<ReadFileResponse> {
    return this.requestJson<ReadFileResponse>('GET', `/sandbox/${encodeURIComponent(idOrAlias)}/files/read`, {
      query: { path },
    });
  }

  writeFile(idOrAlias: string, payload: WriteFilePayload): Promise<WriteFileResponse> {
    return this.requestJson<WriteFileResponse>('POST', `/sandbox/${encodeURIComponent(idOrAlias)}/files/write`, {
      body: {
        path: payload.path,
        content: payload.content,
        overwrite: payload.overwrite ?? false,
      },
    });
  }

  uploadFile(idOrAlias: string, payload: UploadFilePayload): Promise<UploadFileResponse> {
    const formData = new FormData();
    formData.set('upload', new Blob([toBinaryPayload(payload.data)]), payload.filename);
    return this.requestJson<UploadFileResponse>('POST', `/sandbox/${encodeURIComponent(idOrAlias)}/files/upload`, {
      body: formData,
    });
  }

  async downloadFile(idOrAlias: string, path: string): Promise<DownloadFileResponse> {
    const response = await this.requestRaw('GET', `/sandbox/${encodeURIComponent(idOrAlias)}/files/download`, {
      query: { path },
    });
    return {
      path,
      data: new Uint8Array(await response.arrayBuffer()),
      contentType: response.headers.get('content-type'),
    };
  }

  deleteFile(idOrAlias: string, path: string): Promise<{ ok: boolean }> {
    return this.requestJson<{ ok: boolean }>('DELETE', `/sandbox/${encodeURIComponent(idOrAlias)}/files`, {
      query: { path },
    });
  }

  private async requestJson<T>(method: string, path: string, options: RequestOptions = {}): Promise<T> {
    const response = await this.requestRaw(method, path, options);
    const text = await response.text();
    if (!text) return null as T;
    const payload = JSON.parse(text) as ApiEnvelope<T>;
    if (!this.isEnvelope(payload)) {
      throw new VergeServerError(`invalid response envelope from ${method} ${path}`);
    }
    return payload.data as T;
  }

  private async requestRaw(method: string, path: string, options: RequestOptions = {}): Promise<Response> {
    const headers = new Headers(options.headers ?? {});
    headers.set('Authorization', `Bearer ${this.token}`);

    const init: RequestInit = { method, headers };
    if (options.signal !== undefined) {
      init.signal = options.signal;
    }
    if (options.body !== undefined) {
      if (
        typeof options.body === 'string'
        || options.body instanceof Blob
        || options.body instanceof FormData
        || options.body instanceof URLSearchParams
        || options.body instanceof ArrayBuffer
        || ArrayBuffer.isView(options.body)
      ) {
        init.body = options.body as BodyInit;
      } else {
        headers.set('Content-Type', 'application/json');
        init.body = JSON.stringify(options.body);
      }
    }

    const response = await this.fetchImpl(this.buildUrl(path, options.query), init);
    if (response.ok) {
      return response;
    }

    const detail = await this.extractError(response);
    if (response.status === 401) throw new VergeAuthError(detail || 'authentication failed');
    if (response.status === 404) throw new VergeNotFoundError(detail || 'resource not found');
    if (response.status === 409) throw new VergeConflictError(detail || 'request conflict');
    if (response.status === 413) throw new VergeValidationError(detail || 'payload too large');
    if (response.status === 422) throw new VergeValidationError(detail || 'validation failed');
    throw new VergeServerError(`${response.status}: ${detail || 'request failed'}`);
  }

  private buildUrl(path: string, query: RequestOptions['query']): string {
    const url = new URL(`${this.baseUrl}${path}`);
    for (const [key, value] of Object.entries(query ?? {})) {
      if (value === undefined) continue;
      url.searchParams.set(key, String(value));
    }
    return url.toString();
  }

  private async extractError(response: Response): Promise<string> {
    const text = await response.text();
    if (!text) return '';
    try {
      const parsed = JSON.parse(text) as RequestErrorBody;
      if (typeof parsed.message === 'string') return parsed.message;
      return text;
    } catch {
      return text;
    }
  }

  private isEnvelope<T>(payload: ApiEnvelope<T> | T): payload is ApiEnvelope<T> {
    return Boolean(payload && typeof payload === 'object' && 'code' in payload && 'message' in payload && 'data' in payload);
  }
}
