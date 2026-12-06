(function () {
  let accounts = null;
  const devicesByUrl = new Map();
  const pending = new Map();

  // A completed HTTP error must never be treated as dashboard data.
  async function fetchJson(url, init) {
    const res = await fetch(url, init);
    if (res.status === 401) {
      window.location.assign('/login');
      throw new Error('HTTP 401');
    }
    if (!res.ok) {
      const error = new Error('HTTP ' + res.status);
      error.response = res;
      throw error;
    }
    return res.json();
  }

  function coalesce(url, load) {
    if (!pending.has(url)) {
      pending.set(url, load().finally(() => pending.delete(url)));
    }
    return pending.get(url);
  }

  function loadAccounts(reload = false) {
    if (accounts && !reload) return Promise.resolve(accounts);
    return coalesce('/api/accounts', async () => {
      const data = await fetchJson('/api/accounts');
      accounts = data.accounts || [];
      return accounts;
    });
  }

  function selectedAccount() {
    if (!accounts) return null;
    const stored = localStorage.getItem('owletSelectedAccountId');
    return accounts.find(account => String(account.id) === stored) || accounts[0] || null;
  }

  function selectAccount(id) {
    localStorage.setItem('owletSelectedAccountId', id);
    localStorage.removeItem('owletSelectedDeviceSerial');
  }

  function deviceUrl(account) {
    return account ? '/api/devices?account=' + encodeURIComponent(account.id) : '/api/devices';
  }

  async function loadDevices(url, attempts, reload = false) {
    if (devicesByUrl.has(url) && !reload) return;
    let wait = 500;
    for (let attempt = 1; ; attempt++) {
      try {
        await coalesce(url, async () => {
          const data = await fetchJson(url);
          devicesByUrl.set(url, data.devices || []);
        });
        return;
      } catch (error) {
        if (attempt >= attempts) {
          const discoveryError = new Error('Could not load devices', { cause: error });
          discoveryError.devices = true;
          throw discoveryError;
        }
        await new Promise(resolve => setTimeout(resolve, wait));
        if (devicesByUrl.has(url)) return;
        wait *= 2;
      }
    }
  }

  // The shell refreshes its device list on its own cadence. Report pages use
  // the account-scoped device endpoint and can retry discovery before booting.
  async function loadShellContext(reload = false) {
    await Promise.all([loadAccounts(reload), loadDevices('/api/devices', 1, reload)]);
    return context(true);
  }

  async function initializeReport(initialize, attempts) {
    await loadAccounts();
    for (;;) {
      const url = deviceUrl(selectedAccount());
      await loadDevices(url, attempts);
      const current = context();
      // The picker can change while discovery is in flight. Wait for the newly
      // selected account's devices before making any device-scoped requests.
      if (url !== deviceUrl(current.account)) continue;
      const result = await initialize(current);
      if (url === deviceUrl(selectedAccount())) return result;
    }
  }

  function context(shell = false) {
    const account = selectedAccount();
    const devices = devicesByUrl.get(shell ? '/api/devices' : deviceUrl(account)) || [];
    const matching = shell
      ? devices.filter(device => account && String(device.account_id) === String(account.id))
      : devices;
    const stored = localStorage.getItem('owletSelectedDeviceSerial');
    const device = matching.find(item => item.serial === stored) || matching[0] || null;
    return { accounts: accounts || [], account, devices, device };
  }

  function scopeQuery({ shell = false, withDevice = true } = {}) {
    const { account, device } = context(shell);
    const query = [];
    if (account) query.push('account=' + encodeURIComponent(account.id));
    if (withDevice && device?.serial) query.push('device=' + encodeURIComponent(device.serial));
    return query.length ? '&' + query.join('&') : '';
  }

  async function patchAccount(account, body, keepalive = false) {
    if (!account) return null;
    const data = await fetchJson('/api/accounts/' + encodeURIComponent(account.id), {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body), keepalive
    }).catch(() => null);
    const saved = data?.account;
    if (!saved || String(saved.id) !== String(account.id)) return null;
    const index = accounts.findIndex(item => String(item.id) === String(saved.id));
    if (index >= 0) accounts[index] = saved;
    if (String(selectedAccount()?.id) !== String(saved.id)) return null;
    document.dispatchEvent(new CustomEvent('owlet:prefs-changed', { detail: saved }));
    return saved;
  }

  function startReport(initialize, onError, deviceAttempts = 1) {
    return new Promise(resolve => {
      let wait = 5000;
      async function boot() {
        try {
          resolve(await initializeReport(initialize, deviceAttempts));
        } catch (error) {
          onError(error);
          setTimeout(boot, wait);
          wait = Math.min(30000, wait * 2);
        }
      }
      boot();
    });
  }

  // Keep overlapping polls so a slow collector cannot block the next tick.
  // Callers can still consume side effects from an older in-scope response.
  function refreshGate(scope) {
    let started = 0, settled = 0;
    return function begin() {
      const request = ++started;
      const requestedScope = scope();
      const inScope = () => scope() === requestedScope;
      return {
        inScope,
        settle() {
          if (!inScope() || request < settled) return false;
          settled = request;
          return true;
        }
      };
    };
  }

  window.owletRuntime = {
    shellContext: () => context(true), fetchJson, loadAccounts, loadShellContext, patchAccount,
    scopeQuery, selectAccount, startReport, refreshGate
  };
})();
