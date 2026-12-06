const assert = require('node:assert/strict');
const { test } = require('node:test');
const { loadPage } = require('./harness/browser.cjs');

const bootData = {
  '/api/accounts': { accounts: [] },
  '/api/devices': { devices: [] },
  '/api/events': { events: [] },
  '/api/health': { version: '1.2.3' },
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

test('a notification opens the focus modal in place', async t => {
  const recordedAt = '2026-01-15T10:00:00.000Z';
  const { document, requests, advance } = await loadPage(t, 'shell', {
    api(request) {
      if (request.url.pathname === '/api/notifications') {
        return { json: { items: [{ recorded_at: recordedAt, title: 'Earlier event', message: 'Details' }] } };
      }
      if (request.url.pathname === '/api/readings/window') return { json: [] };
      return bootApi(request);
    },
  });
  document.getElementById('shellBell').click();
  await advance(0);
  const link = document.querySelector('#bellList .bell-item');
  assert.equal(link.getAttribute('href'), '/?focus=' + encodeURIComponent(recordedAt) + '&span=30&label=Earlier%20event');
  link.click();
  await advance(0);
  assert.equal(document.getElementById('focusBackdrop').hidden, false);
  assert.match(document.getElementById('focusTitle').textContent, /^Earlier event/);
  const trace = requests.find(({ url }) => url.pathname === '/api/readings/window');
  assert.equal(trace.url.searchParams.get('around'), recordedAt);
  assert.equal(trace.url.searchParams.get('span'), '30');
});

test('opening a focus URL waits for the account and device scope', async t => {
  const recordedAt = '2026-01-15T10:00:00.000Z';
  const { document, requests, advance } = await loadPage(t, 'today', {
    query: '?focus=' + encodeURIComponent(recordedAt) + '&span=120&label=Shared%20moment',
    api(request) {
      if (request.url.pathname === '/api/accounts') {
        return { json: { accounts: [{ id: 7, email: 'owner@owlet.test' }] }, delay: 50 };
      }
      if (request.url.pathname === '/api/devices') {
        return { json: { devices: [{ account_id: 7, serial: 'SOCK7' }] } };
      }
      if (request.url.pathname === '/api/readings/window') return { json: [] };
      return bootApi(request);
    },
  });
  const backdrop = document.getElementById('focusBackdrop');
  assert.equal(backdrop.hidden, true);
  await advance(50);
  assert.equal(backdrop.hidden, false);
  assert.match(document.getElementById('focusTitle').textContent, /^Shared moment/);
  const trace = requests.find(({ url }) => url.pathname === '/api/readings/window');
  assert.equal(trace.url.searchParams.get('around'), recordedAt);
  assert.equal(trace.url.searchParams.get('span'), '120');
  assert.equal(trace.url.searchParams.get('account'), '7');
  assert.equal(trace.url.searchParams.get('device'), 'SOCK7');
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

test('Today updates its refresh cadence, stale vitals and chart gaps after a poll interval change', async t => {
  const now = Date.UTC(2026, 0, 15, 12);
  const account = { id: 1, poll_interval_seconds: 5, dashboard_preferences: {} };
  const readings = [285, 280, 130, 125].map(age => ({
    recorded_at: new Date(now - age * 1000).toISOString(),
    heart_rate: 110,
    oxygen_saturation: 97,
  }));
  const { window, document, requests, advance } = await loadPage(t, 'today', {
    now,
    api(request) {
      if (request.url.pathname === '/api/accounts') return { json: { accounts: [account] } };
      if (request.method === 'PATCH' && request.url.pathname === '/api/accounts/1') {
        account.poll_interval_seconds = JSON.parse(request.body).poll_interval_seconds;
        return { json: { account } };
      }
      if (request.url.pathname === '/api/readings') return { json: readings };
      return bootApi(request);
    },
  });
  const refreshes = () => requests.filter(({ url }) =>
    url.pathname === '/api/readings' && url.searchParams.get('hours') === '1').length;
  const stale = () => document.getElementById('card-o2').classList.contains('stale');
  const traceCount = () => document.querySelectorAll('#o2G polyline').length;
  const interval = document.getElementById('pollIntervalSetting');
  async function setIntervalPref(seconds) {
    interval.value = String(seconds);
    interval.dispatchEvent(new window.Event('change', { bubbles: true }));
    await advance(0);
  }

  const bootRefreshes = refreshes();
  await advance(5_000);
  assert.equal(refreshes(), bootRefreshes + 1);
  assert.equal(stale(), true);
  assert.equal(traceCount(), 2);

  await setIntervalPref(60);
  assert.equal(stale(), false);
  assert.equal(traceCount(), 1);
  await advance(59_999);
  assert.equal(refreshes(), bootRefreshes + 1);
  await advance(1);
  assert.equal(refreshes(), bootRefreshes + 2);

  await setIntervalPref(5);
  assert.equal(stale(), true);
  assert.equal(traceCount(), 2);
  await advance(5_000);
  assert.equal(refreshes(), bootRefreshes + 3);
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
  assert.equal(requests.some(({ url }) => url.pathname === '/api/oxygen-challenges'), false);
});
