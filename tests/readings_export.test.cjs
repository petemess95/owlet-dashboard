const assert = require('node:assert/strict');
const { test } = require('node:test');
const { loadPage } = require('./harness/browser.cjs');

test('Settings links each CSV range to the selected account and device', async t => {
  const { window, document } = await loadPage(t, 'shell', {
    storage: { owletSelectedAccountId: '2', owletSelectedDeviceSerial: 'SOCK & 3' },
    api({ url }) {
      if (url.pathname === '/api/accounts') {
        return { json: { accounts: [{ id: 1, email: 'first@test' }, { id: 2, email: 'second@test' }] } };
      }
      if (url.pathname === '/api/devices') {
        return { json: { devices: [
          { account_id: 1, serial: 'SOCK-1' },
          { account_id: 2, serial: 'SOCK-2' },
          { account_id: 2, serial: 'SOCK & 3' },
        ] } };
      }
      return { json: {} };
    },
  });
  window.owletOpenSettings('device');
  const range = document.getElementById('readingsExportRange');
  const link = document.getElementById('readingsExportLink');
  assert.equal(range.disabled, false);
  assert.ok(link.hasAttribute('download'));
  assert.equal(range.value, '24');
  assert.deepEqual(Array.from(range.options, option => option.textContent), [
    'Last 24 hours', 'Last 7 days', 'All time',
  ]);

  for (const value of ['24', '168', '']) {
    range.value = value;
    range.dispatchEvent(new window.Event('change', { bubbles: true }));
    const url = new URL(link.href);
    assert.equal(url.pathname, '/api/readings.csv');
    assert.equal(url.searchParams.get('hours'), value || null);
    assert.equal(url.searchParams.get('account'), '2');
    assert.equal(url.searchParams.get('device'), 'SOCK & 3');
  }
});
