const assert = require('node:assert/strict');
const { test } = require('node:test');
const { loadPage } = require('./harness/browser.cjs');

const bootData = {
  '/api/accounts': { accounts: [] },
  '/api/devices': { devices: [] },
  '/api/events': { events: [] },
  '/api/health': { version: '1.2.3' },
  '/api/oxygen-challenges': { items: [] },
  '/api/readings': [],
  '/api/rollups': { rollups: [] },
  '/api/widget': {},
};

function bootApi({ method, url }) {
  if (method === 'GET' && Object.hasOwn(bootData, url.pathname)) {
    return { json: bootData[url.pathname] };
  }
}

test('shell boots and refreshes with fake time', async t => {
  let widgetPolls = 0;
  const { document, requests, advance } = await loadPage(t, 'shell', {
    storage: { owletTheme: 'dark' },
    api(request) {
      if (request.url.pathname === '/api/widget') {
        widgetPolls += 1;
        return { json: { battery: widgetPolls === 1 ? 80 : 75 }, delay: 250 };
      }
      return bootApi(request);
    },
  });
  const battery = document.getElementById('shellBattPct');
  assert.equal(document.documentElement.dataset.theme, 'dark');
  assert.equal(document.getElementById('appVersion').textContent, 'Server v1.2.3');
  assert.equal(battery.textContent, '—');
  await advance(250);
  assert.equal(battery.textContent, '80%');
  await advance(10_000);
  assert.equal(battery.textContent, '75%');
  assert.equal(requests.filter(({ url }) => url.pathname === '/api/widget').length, 2);
});

test('desktop logout disconnects only the selected account', async t => {
  const { window, document, requests, advance } = await loadPage(t, 'shell', {
    storage: { owletSelectedAccountId: '2' },
    api(request) {
      const { method, url } = request;
      if (url.pathname === '/api/health') return { json: { desktop_mode: true } };
      if (url.pathname === '/api/accounts') return { json: { accounts: [
        { id: 1, email: 'first@owlet.test' },
        { id: 2, email: 'second@owlet.test' },
      ] } };
      if (method === 'POST' && url.pathname === '/api/accounts/2/disconnect') {
        return { json: { ok: true } };
      }
      return bootApi(request);
    },
  });
  window.confirm = message => {
    assert.match(message, /second@owlet\.test/);
    return true;
  };
  const logout = document.getElementById('logoutOwlet');
  assert.equal(logout.hidden, false);
  assert.equal(document.getElementById('switchServer'), null);
  logout.click();
  await advance(0);
  assert.deepEqual(
    requests.filter(({ method }) => method === 'POST').map(({ url }) => url.pathname),
    ['/api/accounts/2/disconnect'],
  );
});

test('Today boots with an empty readings response', async t => {
  const { document, requests } = await loadPage(t, 'today', { api: bootApi });
  assert.ok(requests.some(({ url }) => url.pathname === '/api/readings'));
  assert.equal(document.getElementById('statusLine').textContent, 'No readings in the last hour.');
});

test('Tonight boots with an empty rollup response', async t => {
  const { document, requests } = await loadPage(t, 'tonight', { api: bootApi });
  assert.ok(requests.some(({ url }) => url.pathname === '/api/rollups'));
  assert.match(document.getElementById('content').textContent, /No night to report here yet/);
});

test('Rhythms boots with an empty rollup response', async t => {
  const { document, requests } = await loadPage(t, 'rhythms', { api: bootApi });
  assert.ok(requests.some(({ url }) => url.pathname === '/api/rollups' && url.searchParams.get('bucket') === '30m'));
  assert.match(document.getElementById('content').textContent, /Nothing to chart yet/);
});
