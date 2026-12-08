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

test('widget renders a sock warning at grace, gives oxygen priority, and clears on reconnect', async t => {
  const now = Date.UTC(2026, 0, 15, 12);
  let clock;
  const { window, document, advance } = await loadPage(t, 'widget', {
    query: '?size=compact',
    now,
    api({ url }) {
      assert.equal(url.pathname, '/api/alert-state');
      assert.equal(url.searchParams.get('supports'), 'disconnected');
      const elapsed = (clock ? clock() : now) - now;
      const disconnected = elapsed >= 90_000 && elapsed < 94_000;
      const mixed = disconnected && elapsed >= 92_000;
      const offline = elapsed < 94_000;
      const sock = {
        account_id: 1, device_serial: 'A1', disconnect_id: disconnected ? 'outage-1' : null,
        level: disconnected ? 'amber' : 'none', disconnected, sock_reporting: !offline,
        spo2: 97, heart_rate: 120,
      };
      const oxygen = { level: 'amber', sock_reporting: true, spo2: 88, heart_rate: 130 };
      return { json: {
        level: sock.level, active_level: sock.level, disconnected, collecting: true,
        devices: mixed ? [sock, oxygen] : [sock],
      } };
    },
  });
  clock = () => window.Date.now();
  await advance(89_999);
  assert.match(document.getElementById('status').textContent, /^Sock off$/);
  await advance(1);
  assert.equal(document.getElementById('spo2').textContent, 'Sock not reporting');
  await advance(2000);
  assert.match(document.getElementById('status').textContent, /^Oxygen warning/);
  await advance(2000);
  assert.equal(document.getElementById('spo2').textContent, '97%');
  assert.equal(document.getElementById('snooze').hidden, true);
});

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

test('the bell and focus modal use the selected account and device', async t => {
  const recordedAt = '2026-01-15T10:00:00.000Z';
  const { document, requests, advance } = await loadPage(t, 'shell', {
    storage: selectedStorage,
    api(request) {
      if (request.url.pathname === '/api/notifications') {
        return { json: { items: [{ recorded_at: recordedAt, title: 'Earlier event', message: 'Details' }] } };
      }
      if (request.url.pathname === '/api/readings/window') return { json: [] };
      return scopedApi(request);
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
  const notification = requests.find(({ url }) => url.pathname === '/api/notifications');
  const trace = requests.find(({ url }) => url.pathname === '/api/readings/window');
  for (const { url } of [notification, trace]) {
    assert.equal(url.searchParams.get('account'), '2');
    assert.equal(url.searchParams.get('device'), 'SOCK B');
  }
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

const accountName = '<span data-name-markup>Family & Friends</span>';
const babyName = '<em data-name-markup>Little & Loved</em>';
const selectedStorage = { owletSelectedAccountId: '2', owletSelectedDeviceSerial: 'SOCK B' };
const scopedNow = new Date(2026, 0, 15, 22).getTime();

function liveReading(oxygen = 97, recordedAt = scopedNow) {
  return {
    recorded_at: new Date(recordedAt).toISOString(),
    heart_rate: 110,
    oxygen_saturation: oxygen,
  };
}

function nightRollups(minutes = 30) {
  const buckets = minutes / 5;
  return Array.from({ length: buckets }, (_, i) => ({
    bucket_start: new Date(scopedNow - (buckets - i) * 300_000).toISOString(),
    avg_oxygen_saturation: 97,
    min_oxygen_saturation: 97,
    avg_heart_rate: 110,
    sleep_seconds: 300,
    light_sleep_seconds: 300,
    measured_seconds: 300,
  }));
}

function scopedApi(request) {
  const { method, url } = request;
  if (method === 'GET') {
    switch (url.pathname) {
      case '/api/accounts':
        return { json: { accounts: [
          { id: 1, display_name: 'First family' },
          {
            id: 2, display_name: accountName, poll_interval_seconds: 60,
            dashboard_preferences: { baby_name: babyName },
          },
        ] } };
      case '/api/devices': {
        const devices = [
          { account_id: 1, serial: 'SOCK X' },
          { account_id: 2, serial: 'SOCK A' },
          { account_id: 2, serial: 'SOCK B' },
        ];
        const account = url.searchParams.get('account');
        return { json: { devices: account ? devices.filter(d => String(d.account_id) === account) : devices } };
      }
      case '/api/readings':
        return { json: [liveReading()] };
      case '/api/rollups':
        return { json: { rollups: nightRollups() } };
      case '/api/widget':
        return { json: { updated_at: new Date(scopedNow).toISOString(), battery: 80 } };
    }
  }
  return bootApi(request);
}

test('sock warning settings show defaults and save to the selected account', async t => {
  const prefs = {};
  const { document, window, requests, advance } = await loadPage(t, 'shell', {
    now: scopedNow,
    storage: selectedStorage,
    api(request) {
      if (request.method === 'PATCH' && request.url.pathname === '/api/accounts/2') {
        Object.assign(prefs, JSON.parse(request.body).dashboard_preferences);
        return { json: { account: { id: 2, poll_interval_seconds: 60, dashboard_preferences: prefs } } };
      }
      return scopedApi(request);
    },
  });
  const enabled = document.getElementById('alertDisconnectSetting');
  const grace = document.getElementById('alertDisconnectGraceSetting');
  assert.equal(enabled.checked, true);
  assert.equal(grace.value, '90');
  enabled.click();
  await advance(0);
  grace.value = '120';
  grace.dispatchEvent(new window.Event('change', { bubbles: true }));
  await advance(0);
  assert.equal(enabled.checked, false);
  assert.equal(grace.value, '120');
  assert.deepEqual(requests.filter(({ method }) => method === 'PATCH').map(({ url, body }) => [
    url.pathname, JSON.parse(body).dashboard_preferences,
  ]), [
    ['/api/accounts/2', { alert_disconnect_enabled: false }],
    ['/api/accounts/2', { alert_disconnect_seconds: 120 }],
  ]);
});

for (const { page, nameSelector, pageData } of [
  { page: 'shell', nameSelector: '#profileMenuSubtitle', pageData: [] },
  { page: 'today', nameSelector: '#statusLine', pageData: ['/api/readings', '/api/rollups', '/api/events'] },
  { page: 'tonight', nameSelector: '#lede', pageData: ['/api/rollups'] },
  { page: 'rhythms', nameSelector: '#title', pageData: ['/api/rollups', '/api/events'] },
]) {
  test(page + ' waits for discovery, scopes data requests and renders names as text', async t => {
    const { document, requests, advance } = await loadPage(t, page, {
      now: scopedNow,
      storage: selectedStorage,
      api(request) {
        const reply = scopedApi(request);
        if (request.url.pathname === '/api/accounts') return { ...reply, delay: 50 };
        if (request.url.pathname === '/api/devices') return { ...reply, delay: 75 };
        return reply;
      },
    });
    const paths = ['/api/widget', ...pageData];
    const dataRequests = () => requests.filter(({ url }) => paths.includes(url.pathname));
    await advance(49);
    assert.equal(dataRequests().length, 0);
    await advance(75);
    assert.ok(dataRequests().every(({ url }) => url.pathname === '/api/widget' && url.searchParams.get('hours') === '1'));
    await advance(1);
    for (const path of paths) {
      assert.ok(dataRequests().some(({ url }) => url.pathname === path), path);
    }
    for (const { url } of dataRequests()) {
      assert.equal(url.searchParams.get('account'), '2', url.href);
      assert.equal(url.searchParams.get('device'), url.pathname === '/api/events' ? null : 'SOCK B', url.href);
    }
    if (page !== 'shell') {
      assert.ok(requests.some(({ url }) => url.pathname === '/api/devices' && url.searchParams.get('account') === '2'));
    }
    assert.equal(document.getElementById('accountSelect').selectedOptions[0].textContent, accountName);
    assert.ok(document.querySelector(nameSelector).textContent.includes(babyName), nameSelector);
    assert.equal(document.querySelector('[data-name-markup]'), null);
  });

  test(page + ' keeps the saved poll preference on failure and publishes successful saves', async t => {
    const { document, window, requests, advance } = await loadPage(t, page, {
      now: scopedNow,
      storage: selectedStorage,
      api(request) {
        if (request.method === 'PATCH' && request.url.pathname === '/api/accounts/2') {
          const seconds = JSON.parse(request.body).poll_interval_seconds;
          if (seconds === 5) return { status: 404, json: { detail: 'Account not found' } };
          return { json: { account: { id: 2, poll_interval_seconds: seconds, dashboard_preferences: {} } } };
        }
        return scopedApi(request);
      },
    });
    const published = [];
    document.addEventListener('owlet:prefs-changed', event => published.push(event.detail));
    const interval = document.getElementById('pollIntervalSetting');
    async function save(seconds) {
      interval.value = String(seconds);
      interval.dispatchEvent(new window.Event('change', { bubbles: true }));
      await advance(0);
    }

    assert.equal(interval.value, '60');
    await save(5);
    assert.deepEqual(published, []);
    assert.equal(interval.value, '60');
    await save(10);
    assert.deepEqual(published.map(account => account.poll_interval_seconds), [10]);
    assert.equal(interval.value, '10');
    assert.deepEqual(requests.filter(({ method }) => method === 'PATCH').map(({ url, body }) => [
      url.pathname, JSON.parse(body),
    ]), [
      ['/api/accounts/2', { poll_interval_seconds: 5 }],
      ['/api/accounts/2', { poll_interval_seconds: 10 }],
    ]);
  });
}

test('shell waits for device discovery to recover before polling the widget or opening a focus link', async t => {
  let deviceRequests = 0;
  const { document, requests, advance } = await loadPage(t, 'today', {
    now: scopedNow,
    query: '?focus=' + encodeURIComponent(new Date(scopedNow).toISOString()),
    storage: selectedStorage,
    api(request) {
      const { url } = request;
      if (url.pathname === '/api/devices' && !url.searchParams.has('account') && ++deviceRequests === 1) {
        return { status: 503, json: { detail: 'Service unavailable' } };
      }
      if (url.pathname === '/api/readings/window') return { json: [] };
      return scopedApi(request);
    },
  });
  const shellRequests = () => requests.filter(({ url }) =>
    url.pathname === '/api/readings/window' ||
    (url.pathname === '/api/widget' && url.searchParams.get('hours') === '1'));
  assert.equal(shellRequests().length, 0);
  assert.equal(document.getElementById('focusBackdrop').hidden, true);
  await advance(10_000);
  assert.deepEqual(shellRequests().map(({ url }) => url.pathname), ['/api/readings/window', '/api/widget']);
  for (const { url } of shellRequests()) {
    assert.equal(url.searchParams.get('account'), '2');
    assert.equal(url.searchParams.get('device'), 'SOCK B');
  }
  assert.equal(document.getElementById('focusBackdrop').hidden, false);
  assert.equal(document.getElementById('shellBattPct').textContent, '80%');
});

test('shell retains the last battery reading after a failure and clears the non-live status on recovery', async t => {
  let widgetRequests = 0;
  const { document, advance } = await loadPage(t, 'shell', {
    now: scopedNow,
    storage: selectedStorage,
    api(request) {
      if (request.url.pathname === '/api/widget' && ++widgetRequests === 2) {
        return { status: 503, json: { battery: 1 } };
      }
      return scopedApi(request);
    },
  });
  const battery = document.getElementById('shellBattPct');
  const dot = document.getElementById('shellDot');
  assert.equal(battery.textContent, '80%');
  assert.match(dot.title, /^Live/);
  await advance(10_000);
  assert.equal(battery.textContent, '80%');
  assert.match(dot.title, /could not refresh.*last known/i);
  await advance(10_000);
  assert.match(dot.title, /^Live/);
});

test('shell keeps the newer widget reading and delivers a delayed in-scope low-oxygen alert', async t => {
  let widgetRequests = 0;
  const { document, window, advance } = await loadPage(t, 'shell', {
    now: scopedNow,
    storage: selectedStorage,
    api(request) {
      if (request.url.pathname === '/api/widget') {
        const battery = [80, 91, 82][widgetRequests++];
        if (battery === 91) {
          return { delay: 11_000, json: { battery, latest_notification: {
            id: 42, severity: 'critical', title: 'Low oxygen',
            message: 'Oxygen fell below your alert threshold.',
            recorded_at: new Date(scopedNow + 10_000).toISOString(),
          } } };
        }
        return { json: { battery } };
      }
      return scopedApi(request);
    },
  });
  const notifications = [];
  window.Notification = class {
    static permission = 'granted';
    constructor(title, options) { notifications.push({ title, tag: options.tag }); }
  };
  const battery = document.getElementById('shellBattPct');
  await advance(20_000);
  assert.equal(battery.textContent, '82%');
  await advance(1_000);
  assert.equal(battery.textContent, '82%');
  assert.equal(document.querySelector('#toastRack .toast.critical b').textContent, 'Low oxygen');
  assert.deepEqual(notifications, [{ title: 'Low oxygen', tag: 'owlet-42' }]);
});

test('Today keeps its last readings on failure and rejects an older refresh result', async t => {
  let liveRequests = 0;
  const { document, advance } = await loadPage(t, 'today', {
    now: scopedNow,
    storage: selectedStorage,
    api(request) {
      if (request.url.pathname === '/api/readings' && request.url.searchParams.get('hours') === '1') {
        liveRequests += 1;
        if (liveRequests === 3) return { status: 503, json: [liveReading(94)] };
        if (liveRequests === 4) return { delay: 61_000, json: [liveReading(96, scopedNow + 120_000)] };
        if (liveRequests === 5) return { json: [liveReading(98, scopedNow + 180_000)] };
      }
      return scopedApi(request);
    },
  });
  const oxygen = document.getElementById('card-o2');
  const live = document.getElementById('tsLive');
  assert.match(oxygen.textContent, /97%/);
  assert.match(live.textContent, /● live/);
  await advance(60_000);
  assert.match(oxygen.textContent, /97%/);
  assert.match(live.textContent, /not live/);
  await advance(120_000);
  assert.match(oxygen.textContent, /98%/);
  assert.match(live.textContent, /● live/);
  await advance(1_000);
  assert.match(oxygen.textContent, /98%/);
});

test('Tonight keeps its report after a failure and respects the selected night and newer refresh', async t => {
  let rollupRequests = 0;
  const { document, advance } = await loadPage(t, 'tonight', {
    now: scopedNow,
    storage: selectedStorage,
    api(request) {
      if (request.url.pathname === '/api/rollups') {
        rollupRequests += 1;
        if (rollupRequests === 2) return { status: 503, json: { rollups: [] } };
        if (rollupRequests === 3) return { delay: 1000, json: { rollups: nightRollups(35) } };
        if (rollupRequests === 4) return { delay: 301_000, json: { rollups: nightRollups(40) } };
        if (rollupRequests === 5) return { json: { rollups: nightRollups(45) } };
      }
      return scopedApi(request);
    },
  });
  const title = document.getElementById('nightTitle');
  const status = document.getElementById('nightSub');
  assert.match(title.textContent, /Slept 30m so far/);
  assert.match(status.textContent, /still collecting/);
  await advance(300_000);
  assert.match(title.textContent, /Slept 30m so far/);
  assert.match(status.textContent, /refresh failed.*last known data/);

  await advance(300_000);
  document.getElementById('prevNight').click();
  const earlierStatus = status.textContent;
  assert.equal(title.textContent, 'No night recorded');
  await advance(1_000);
  assert.equal(title.textContent, 'No night recorded');
  assert.equal(status.textContent, earlierStatus);
  document.getElementById('nextNight').click();
  assert.match(title.textContent, /Slept 35m so far/);
  assert.match(status.textContent, /still collecting/);

  await advance(599_000);
  assert.match(title.textContent, /Slept 45m so far/);
  await advance(1_000);
  assert.match(title.textContent, /Slept 45m so far/);
});

test('Rhythms retries a failed initial rollup and keeps its one-shot reports after recovery', async t => {
  let primaryRollups = 0;
  const { document, requests, advance } = await loadPage(t, 'rhythms', {
    now: scopedNow,
    storage: selectedStorage,
    api(request) {
      const { url } = request;
      if (url.pathname === '/api/rollups' && url.searchParams.get('bucket') === '30m' && ++primaryRollups === 1) {
        return { status: 503, json: { rollups: [] } };
      }
      return scopedApi(request);
    },
  });
  const content = document.getElementById('content');
  assert.match(content.textContent, /Could not load readings.*Retrying/);
  await advance(5_000);
  assert.match(content.textContent, /Two weeks, half-hour by half-hour/);
  assert.equal(primaryRollups, 2);
  const rollupRequests = () => requests.filter(({ url }) => url.pathname === '/api/rollups').length;
  const count = rollupRequests();
  const report = content.innerHTML;
  await advance(300_000);
  assert.equal(rollupRequests(), count);
  assert.equal(content.innerHTML, report);
});
