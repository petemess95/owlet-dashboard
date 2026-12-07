const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(resolve(__dirname, '../app/static/pages/runtime.js'), 'utf8');
const json = data => ({ ok: true, json: async () => data });

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

function load(fetch) {
  const storage = new Map();
  const redirects = [];
  const window = { location: { assign: url => redirects.push(url) } };
  const localStorage = {
    getItem: key => storage.get(key) || null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  };
  vm.runInNewContext(source, { window, localStorage, fetch, setTimeout });
  return { runtime: window.owletRuntime, redirects };
}

test('the shell and report share accounts, and a switch during discovery waits for the new device', async () => {
  const requests = [];
  const { promise: oldDevices, resolve: finishOldDevices } = deferred();
  const { promise: newRequest, resolve: startNewDevices } = deferred();
  const { promise: newDevices, resolve: finishNewDevices } = deferred();
  const { runtime } = load(async url => {
    requests.push(url);
    if (url === '/api/accounts') return json({ accounts: [{ id: 1 }, { id: 2 }] });
    if (url === '/api/devices') return json({ devices: [{ account_id: 1, serial: 'A' }] });
    if (url === '/api/devices?account=1') return oldDevices;
    if (url === '/api/devices?account=2') {
      startNewDevices();
      return newDevices;
    }
    assert.fail(url);
  });

  let reportScope;
  const report = runtime.startReport(() => {
    reportScope = runtime.scopeQuery();
  }, assert.fail);
  await runtime.loadShellContext();
  assert.equal(runtime.scopeQuery({ shell: true }), '&account=1&device=A');
  assert.deepEqual(requests, ['/api/accounts', '/api/devices', '/api/devices?account=1']);

  runtime.selectAccount('2');
  finishOldDevices(json({ devices: [{ serial: 'A' }] }));
  await newRequest;
  assert.equal(reportScope, undefined);
  finishNewDevices(json({ devices: [{ serial: 'B & 2' }] }));
  await report;
  assert.equal(reportScope, '&account=2&device=B%20%26%202');
  assert.equal(runtime.scopeQuery({ withDevice: false }), '&account=2');
});

test('checked requests reject an HTTP failure before reading its body and redirect on 401', async () => {
  const { runtime, redirects } = load(async url => ({
    status: url === '/expired' ? 401 : 503,
    ok: false,
    json: () => assert.fail('read the failure body'),
  }));
  await assert.rejects(runtime.fetchJson('/unavailable'), /HTTP 503/);
  assert.deepEqual(redirects, []);
  await assert.rejects(runtime.fetchJson('/expired'), /HTTP 401/);
  assert.deepEqual(redirects, ['/login']);
});
