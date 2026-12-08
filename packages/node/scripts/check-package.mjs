import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { chmod, copyFile, mkdir, mkdtemp, readFile, rm, stat, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const exec = promisify(execFile);
const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const manifest = JSON.parse(await readFile(join(root, 'package.json'), 'utf8'));
const directory = await mkdtemp(join(tmpdir(), 'verge-browser-package-'));
console.log(`Checking installed tarball in ${directory} (preserved on failure)`);

const packed = await exec('npm', ['pack', '--json', '--pack-destination', directory], { cwd: root });
const [artifact] = JSON.parse(packed.stdout);
assert.equal(artifact.version, manifest.version);
for (const path of ['package.json', 'README.md', 'LICENSE', 'dist/src/index.js', 'dist/src/index.d.ts', 'dist/src/cli.js']) {
  assert.ok(artifact.files.some(file => file.path === path), `Missing packed file: ${path}`);
}
await writeFile(join(directory, 'package.json'), JSON.stringify({ name: 'verge-package-consumer', private: true, type: 'module' }));
await exec('npm', ['install', '--ignore-scripts', '--no-audit', '--no-fund', '--package-lock=false', join(directory, artifact.filename)], { cwd: directory });

await writeFile(join(directory, 'consumer.ts'), `
import { VergeClient, type BrowserEngine, type CreateSandboxPayload, type SessionState, type ImportStateOptions, type ImportStateResponse } from 'verge-browser';
import { runCli } from 'verge-browser/cli';
const engine: BrowserEngine = 'camoufox';
const fpEngine: BrowserEngine = 'fingerprint-chromium';
const payload: CreateSandboxPayload = { browser_engine: engine };
const fpPayload: CreateSandboxPayload = { browser_engine: fpEngine, fingerprint_seed: 424242 };
const sampleState: SessionState = { version: 1, cookies: [{ name: 'sid', value: 'v', domain: '.example.com' }], origins: [] };
const importOpts: ImportStateOptions = { mode: 'replace', restore_url: 'https://example.com' };
const client = new VergeClient({ token: 'package-test' });
void client.createSandbox(payload);
void client.createSandbox(fpPayload);
void client.browserCommand('fox', { action: 'snapshot', interactive: true });
void (client.exportState('fox') as Promise<SessionState>);
void (client.importState('fox', sampleState, importOpts) as Promise<ImportStateResponse>);
void client.waitForSandboxReady('fox');
void runCli;
`);
await exec(process.execPath, [join(root, 'node_modules/typescript/bin/tsc'), '--noEmit', '--strict', '--skipLibCheck', '--target', 'ES2022', '--module', 'NodeNext', '--moduleResolution', 'NodeNext', 'consumer.ts'], { cwd: directory });

const requests = [];
let foxBootPolls = 0;
const server = createServer(async (request, response) => {
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  const body = JSON.parse(Buffer.concat(chunks).toString() || '{}');
  requests.push({ method: request.method, url: request.url, authorization: request.headers.authorization, body });
  if (request.method === 'POST' && request.url === '/sandbox' && body.alias === 'fox-boot') {
    response.writeHead(200, { 'Content-Type': 'application/json' });
    response.end(JSON.stringify({
      code: 0,
      message: 'ok',
      data: { id: 'fox-boot', alias: 'fox-boot', browser_engine: 'camoufox', status: 'STARTING' },
    }));
    return;
  }
  if (request.method === 'GET' && request.url === '/sandbox/fox-boot') {
    foxBootPolls += 1;
    response.writeHead(200, { 'Content-Type': 'application/json' });
    response.end(JSON.stringify({
      code: 0,
      message: 'ok',
      data: {
        id: 'fox-boot',
        alias: 'fox-boot',
        browser_engine: 'camoufox',
        status: foxBootPolls >= 2 ? 'RUNNING' : 'STARTING',
      },
    }));
    return;
  }
  if (request.method === 'GET' && request.url.startsWith('/sandbox/fox/state')) {
    response.writeHead(200, { 'Content-Type': 'application/json' });
    response.end(JSON.stringify({
      code: 0,
      message: 'ok',
      data: {
        version: 1,
        browser_engine: 'camoufox',
        urls: ['https://example.com/'],
        cookies: [{ name: 'sid', value: 'PACK_CHECK_SECRET_999', domain: '.example.com', path: '/', expires: -1, httpOnly: true, secure: true, sameSite: 'Lax' }],
        origins: [],
      },
    }));
    return;
  }
  if (request.method === 'POST' && (request.url === '/sandbox/fox/state' || request.url === '/sandbox/fox-boot/state')) {
    response.writeHead(200, { 'Content-Type': 'application/json' });
    response.end(JSON.stringify({
      code: 0,
      message: 'ok',
      data: {
        mode: body.mode ?? 'merge',
        cookies_imported: (body.state?.cookies ?? []).length,
        cookies_failed: 0,
        origins_imported: 0,
        origins_skipped: 0,
        local_storage_items_imported: 0,
        restored_url: body.restore_url ?? null,
        warnings: [],
      },
    }));
    return;
  }
  const failed = body.ref === '@e9999';
  response.writeHead(failed ? 502 : 200, { 'Content-Type': 'application/json' });
  response.end(JSON.stringify({ code: failed ? 502 : 0, message: failed ? 'stale ref (not retried)' : 'ok', data: failed ? null : { id: 'fox', browser_engine: 'camoufox' } }));
});
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const env = { ...process.env, VERGE_BROWSER_URL: `http://127.0.0.1:${server.address().port}`, VERGE_BROWSER_TOKEN: 'package-test' };
const binary = join(directory, 'node_modules/.bin/verge-browser');

try {
  const version = await exec(binary, ['--version'], { env });
  assert.ok(version.stdout.startsWith(`verge-browser/${manifest.version} `), version.stdout);
  const sandboxHelp = await exec(binary, ['sandbox', '--help'], { env });
  assert.match(sandboxHelp.stdout, /--browser-engine/);
  assert.match(sandboxHelp.stdout, /camoufox/);
  assert.match(sandboxHelp.stdout, /fingerprint-chromium/);
  assert.match(sandboxHelp.stdout, /--fingerprint-seed/);
  assert.match(sandboxHelp.stdout, /--state-file/);
  const stateHelp = await exec(binary, ['state', '--help'], { env });
  assert.match(stateHelp.stdout, /--output/);
  assert.match(stateHelp.stdout, /--input/);
  const browserHelp = await exec(binary, ['browser', '--help'], { env });
  assert.match(browserHelp.stdout, /snapshot/);
  assert.match(browserHelp.stdout, /--tab/);

  await writeFile(join(directory, 'consumer.mjs'), `
import assert from 'node:assert/strict';
import { VergeClient } from 'verge-browser';
import { runCli } from 'verge-browser/cli';
assert.equal(typeof runCli, 'function');
const client = new VergeClient();
assert.equal((await client.createSandbox({ browser_engine: 'camoufox' })).browser_engine, 'camoufox');
await client.browserCommand('fox', { action: 'snapshot', interactive: true });
`);
  await exec(process.execPath, ['consumer.mjs'], { cwd: directory, env });
  assert.deepEqual(requests.shift().body, { kind: 'xvfb_vnc', browser_engine: 'camoufox' });
  assert.deepEqual(requests.shift(), { method: 'POST', url: '/sandbox/fox/browser/command', authorization: 'Bearer package-test', body: { action: 'snapshot', interactive: true } });

  for (const engine of ['chromium', 'cloakbrowser', 'camoufox', 'fingerprint-chromium']) {
    await exec(binary, ['sandbox', 'create', '--browser-engine', engine, '--json'], { env });
    assert.deepEqual(requests.shift(), { method: 'POST', url: '/sandbox', authorization: 'Bearer package-test', body: { kind: 'xvfb_vnc', browser_engine: engine } });
  }

  await exec(binary, ['sandbox', 'create', '--browser-engine', 'fingerprint-chromium', '--fingerprint-seed', '424242', '--json'], { env });
  assert.deepEqual(requests.shift(), { method: 'POST', url: '/sandbox', authorization: 'Bearer package-test', body: { kind: 'xvfb_vnc', browser_engine: 'fingerprint-chromium', fingerprint_seed: 424242 } });

  for (const badSeed of ['0x10', '1e3', '12.5', '0', '-5', '2147483648']) {
    await assert.rejects(
      exec(binary, ['sandbox', 'create', '--browser-engine', 'fingerprint-chromium', '--fingerprint-seed', badSeed, '--json'], { env }),
      error => {
        assert.equal(error.code, 2);
        assert.match(JSON.parse(error.stderr).error, /--fingerprint-seed/);
        return true;
      },
    );
  }
  assert.equal(requests.length, 0, 'Invalid --fingerprint-seed must fail before sending a request');

  const commands = [
    [['open', 'https://example.com', '--tab', 'research'], { action: 'open', url: 'https://example.com', tab: 'research' }],
    [['snapshot', '-i', '--selector', '#main'], { action: 'snapshot', interactive: true, selector: '#main' }],
    [['click', '@e1'], { action: 'click', ref: '@e1' }],
    [['fill', '@e2', ''], { action: 'fill', ref: '@e2', text: '' }],
    [['press', 'Enter'], { action: 'press', key: 'Enter' }],
    [['text', '#result'], { action: 'text', target: '#result' }],
    [['tabs'], { action: 'tabs' }],
    [['switch', '1'], { action: 'switch', index: 1 }],
    [['url'], { action: 'url' }],
    [['title'], { action: 'title' }],
    [['upload', '#file', '/workspace/uploads/test.txt'], { action: 'upload', selector: '#file', path: '/workspace/uploads/test.txt' }],
  ];
  for (const [[action, ...args], payload] of commands) {
    await exec(binary, ['browser', action, 'fox', ...args, '--json'], { env });
    assert.deepEqual(requests.shift(), { method: 'POST', url: '/sandbox/fox/browser/command', authorization: 'Bearer package-test', body: { tab: 'default', ...payload } });
  }

  await assert.rejects(exec(binary, ['browser', 'click', 'fox', '@e9999', '--json'], { env }), error => {
    assert.equal(error.code, 1);
    assert.equal(JSON.parse(error.stderr).error, '502: stale ref (not retried)');
    return true;
  });
  assert.equal(requests.length, 1, 'Failed commands must not be retried');
  requests.length = 0;

  const stateOut = join(directory, 'exported-state.json');
  await writeFile(stateOut, 'old-world-readable\n', 'utf8');
  await chmod(stateOut, 0o644);
  const exportRes = await exec(binary, ['state', 'export', 'fox', '--output', stateOut, '--json'], { env });
  assert.equal(exportRes.stdout.includes('PACK_CHECK_SECRET_999'), false, 'state export --output stdout must not leak secret values');
  const fileStat = await stat(stateOut);
  assert.equal(fileStat.mode & 0o777, 0o600, 'state export --output must atomically replace existing 0644 file with 0600 permissions');
  requests.shift();

  await exec(binary, ['state', 'import', 'fox', '--input', stateOut, '--mode', 'replace', '--restore-url', 'https://example.com', '--json'], { env });
  const importReq = requests.shift();
  assert.equal(importReq.method, 'POST');
  assert.equal(importReq.url, '/sandbox/fox/state');
  assert.equal(importReq.body.mode, 'replace');
  assert.equal(importReq.body.restore_url, 'https://example.com');

  const createWithState = await exec(
    binary,
    [
      'sandbox', 'create',
      '--alias', 'fox-boot',
      '--browser-engine', 'camoufox',
      '--state-file', stateOut,
      '--state-mode', 'replace',
      '--restore-url', 'https://example.com',
      '--json',
    ],
    { env },
  );
  const createOut = JSON.parse(createWithState.stdout);
  assert.equal(createOut.id, 'fox-boot');
  assert.equal(createOut.status, 'RUNNING');
  assert.equal(createOut.state_import.cookies_imported, 1);
  assert.equal(requests.shift().url, '/sandbox');
  assert.equal(requests.shift().url, '/sandbox/fox-boot');
  assert.equal(requests.shift().url, '/sandbox/fox-boot');
  const bootImportReq = requests.shift();
  assert.equal(bootImportReq.method, 'POST');
  assert.equal(bootImportReq.url, '/sandbox/fox-boot/state');
  assert.equal(bootImportReq.body.mode, 'replace');
  assert.equal(bootImportReq.body.restore_url, 'https://example.com');
} finally {
  await new Promise((resolve, reject) => server.close(error => error ? reject(error) : resolve()));
}

if (process.env.VERGE_PACKAGE_OUTPUT_DIR) {
  const output = resolve(process.env.VERGE_PACKAGE_OUTPUT_DIR);
  await mkdir(output, { recursive: true });
  await copyFile(join(directory, artifact.filename), join(output, 'verge-browser.tgz'));
  await writeFile(join(output, 'package-metadata.json'), JSON.stringify({
    name: manifest.name, version: manifest.version, integrity: artifact.integrity,
  }, null, 2) + '\n');
}
await rm(directory, { recursive: true, force: true });
console.log(`verge-browser@${manifest.version}: installed SDK, types, CLI, engine routing and command failures passed`);
