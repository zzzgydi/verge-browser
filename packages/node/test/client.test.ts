import test from 'node:test';
import assert from 'node:assert/strict';

import { VergeClient, type FetchLike } from '../src/client.js';
import { VergeValidationError } from '../src/errors.js';

function createJsonResponse(status: number, body?: unknown): Response {
  const init: ResponseInit = { status };
  if (body !== undefined) {
    init.headers = { 'Content-Type': 'application/json' };
  }
  return new Response(body === undefined ? null : JSON.stringify(body), init);
}

function envelope<T>(data: T, message = 'ok') {
  return { code: 0, message, data };
}

function sandboxResponse(overrides: Record<string, unknown> = {}) {
  return {
    id: 'sbx-1',
    alias: 'shopping',
    kind: 'xvfb_vnc',
    status: 'RUNNING',
    created_at: '2026-03-12T00:00:00Z',
    updated_at: '2026-03-12T00:00:00Z',
    last_active_at: '2026-03-12T00:00:00Z',
    width: 1280,
    height: 1024,
    metadata: {},
    browser: {
      web_socket_debugger_url_present: true,
      viewport: { width: 1280, height: 1024 },
      window_viewport: { x: 0, y: 0, width: 1280, height: 1024 },
      page_viewport: { x: 0, y: 80, width: 1280, height: 944 },
      active_window: { window_id: '1', x: 0, y: 0, title: 'Chromium' },
    },
    ...overrides,
  };
}

test('createSandbox sends metadata and optional fields', async () => {
  let requestBody = '';
  const client = new VergeClient({
    token: 'token',
    fetchImpl: async (_input, init) => {
      requestBody = String(init?.body ?? '');
      return createJsonResponse(201, envelope(sandboxResponse({ metadata: { owner: 'agent' } }), 'sandbox created'));
    },
  });

  await client.createSandbox({ metadata: { owner: 'agent' }, default_url: 'https://example.com' });
  assert.deepEqual(JSON.parse(requestBody), {
    kind: 'xvfb_vnc',
    metadata: { owner: 'agent' },
    default_url: 'https://example.com',
  });
});

test('createSandbox allows xpra kind override', async () => {
  let requestBody = '';
  const client = new VergeClient({
    token: 'token',
    fetchImpl: async (_input, init) => {
      requestBody = String(init?.body ?? '');
      return createJsonResponse(201, envelope(sandboxResponse({ kind: 'xpra' }), 'sandbox created'));
    },
  });

  await client.createSandbox({ kind: 'xpra' });
  assert.equal(JSON.parse(requestBody).kind, 'xpra');
});

test('createSandbox forwards browser engine independently of desktop kind', async () => {
  let body = '';
  const client = new VergeClient({ token: 'test', fetchImpl: async (_url, init) => {
    body = String(init?.body);
    return createJsonResponse(201, envelope(sandboxResponse({ browser_engine: 'cloakbrowser' })));
  } });
  await client.createSandbox({ browser_engine: 'cloakbrowser' });
  assert.deepEqual(JSON.parse(body), { kind: 'xvfb_vnc', browser_engine: 'cloakbrowser' });
});

test('downloadFile returns binary payload and content type', async () => {
  const client = new VergeClient({
    token: 'token',
    fetchImpl: async () => new Response(new Uint8Array([1, 2, 3]), { status: 200, headers: { 'Content-Type': 'application/octet-stream' } }),
  });

  const result = await client.downloadFile('sbx-1', '/workspace/file.bin');
  assert.equal(result.path, '/workspace/file.bin');
  assert.equal(result.contentType, 'application/octet-stream');
  assert.deepEqual(Array.from(result.data), [1, 2, 3]);
});

test('uploadFile uses multipart form data', async () => {
  let capturedBody: BodyInit | null | undefined;
  const client = new VergeClient({
    token: 'token',
    fetchImpl: async (_input, init) => {
      capturedBody = init?.body;
      return createJsonResponse(200, envelope({ path: '/workspace/uploads/file.txt' }, 'file uploaded'));
    },
  });

  await client.uploadFile('sbx-1', { filename: 'file.txt', data: new Uint8Array([104, 105]) });
  assert.ok(capturedBody instanceof FormData);
  const part = capturedBody.get('upload');
  assert.ok(part && typeof part === 'object');
  assert.equal((part as { name?: string }).name, 'file.txt');
});

test('413 responses map to VergeValidationError', async () => {
  const client = new VergeClient({
    token: 'token',
    fetchImpl: async () => createJsonResponse(413, { code: 413, message: 'upload too large', data: null }),
  });

  await assert.rejects(() => client.uploadFile('sbx-1', { filename: 'file.bin', data: new Uint8Array([1]) }), VergeValidationError);
});

test('listFiles includes query path', async () => {
  let requestedUrl = '';
  const fetchImpl: FetchLike = async (input) => {
    requestedUrl = input;
    return createJsonResponse(200, envelope([]));
  };
  const client = new VergeClient({ token: 'token', baseUrl: 'http://127.0.0.1:8000', fetchImpl });

  await client.listFiles('shopping', '/workspace/downloads');
  assert.equal(requestedUrl, 'http://127.0.0.1:8000/sandbox/shopping/files/list?path=%2Fworkspace%2Fdownloads');
});

test('exportState, importState, and waitForSandboxReady work as expected', async () => {
  const requests: Array<{ url: string; method: string; body?: unknown }> = [];
  let pollCount = 0;

  const client = new VergeClient({
    token: 'token',
    baseUrl: 'http://127.0.0.1:8000',
    fetchImpl: async (input, init) => {
      const method = init?.method ?? 'GET';
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      requests.push({ url: String(input), method, body });

      if (method === 'GET' && String(input).includes('/state')) {
        return createJsonResponse(200, envelope({
          version: 1,
          browser_engine: 'chromium',
          urls: ['https://example.com/'],
          cookies: [{ name: 'sid', value: 'v', domain: '.example.com' }],
          origins: [],
        }));
      }
      if (method === 'POST' && String(input).endsWith('/state')) {
        return createJsonResponse(200, envelope({
          mode: 'replace',
          cookies_imported: 1,
          cookies_failed: 0,
          origins_imported: 0,
          origins_skipped: 0,
          local_storage_items_imported: 0,
          restored_url: 'https://example.com',
          warnings: [],
        }));
      }
      if (method === 'GET' && String(input).endsWith('/sandbox/sb_boot')) {
        pollCount += 1;
        return createJsonResponse(200, envelope(sandboxResponse({
          id: 'sb_boot',
          status: pollCount === 1 ? 'STARTING' : 'RUNNING',
        })));
      }
      return createJsonResponse(404, { code: 404, message: 'not found', data: null });
    },
  });

  const exported = await client.exportState('sb_1', { include_local_storage: false });
  assert.equal(exported.cookies.length, 1);
  assert.equal(requests[0]?.url, 'http://127.0.0.1:8000/sandbox/sb_1/state?include_local_storage=false');

  const imported = await client.importState('sb_1', exported, {
    mode: 'replace',
    restore_url: 'https://example.com',
    inject_local_storage: false,
  });
  assert.equal(imported.cookies_imported, 1);
  assert.deepEqual(requests[1]?.body, {
    state: exported,
    mode: 'replace',
    inject_local_storage: false,
    restore_url: 'https://example.com',
  });

  const ready = await client.waitForSandboxReady('sb_boot', { timeoutMs: 2000, pollIntervalMs: 5 });
  assert.equal(ready.status, 'RUNNING');
  assert.equal(pollCount, 2);
});

test('waitForSandboxReady passes AbortSignal and bounds hanging getSandbox requests', async () => {
  let receivedSignal: AbortSignal | undefined;
  const client = new VergeClient({
    token: 'token',
    baseUrl: 'http://127.0.0.1:8000',
    fetchImpl: async (_input, init) => {
      receivedSignal = init?.signal ?? undefined;
      return new Promise((_resolve, reject) => {
        const keepAlive = setTimeout(() => {}, 10_000);
        init?.signal?.addEventListener('abort', () => {
          clearTimeout(keepAlive);
          const err = new Error('The operation was aborted due to timeout');
          err.name = 'TimeoutError';
          reject(err);
        });
      });
    },
  });

  await assert.rejects(
    () => client.waitForSandboxReady('sb_hang', { timeoutMs: 50, pollIntervalMs: 10 }),
    /timed out waiting for sandbox 'sb_hang'/,
  );
  assert.ok(receivedSignal instanceof AbortSignal);
  assert.equal(receivedSignal.aborted, true);
});

