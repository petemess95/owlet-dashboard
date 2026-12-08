const { execFileSync } = require('node:child_process');
const { existsSync } = require('node:fs');
const { readFile } = require('node:fs/promises');
const path = require('node:path');
const { withGlobal } = require('@sinonjs/fake-timers');
const { JSDOM, ResourceLoader, VirtualConsole } = require('jsdom');

const ROOT = path.resolve(__dirname, '../..');
const ORIGIN = 'https://owlet.test';
const PAGE_PATHS = { shell: '/', today: '/', tonight: '/night', rhythms: '/rhythms', widget: '/widget' };
const PAGE_ASSET = /^\/static\/pages\/[a-z0-9_-]+\.(?:css|js)$/;

function renderPage(page) {
  const windows = process.platform === 'win32';
  const venv = path.join(ROOT, '.venv', windows ? 'Scripts/python.exe' : 'bin/python');
  const python = process.env.PYTHON || (existsSync(venv) ? venv : windows ? 'python' : 'python3');
  return execFileSync(python, ['-m', 'tests.harness.render_page', page], {
    cwd: ROOT,
    encoding: 'utf8',
  });
}

class PageResources extends ResourceLoader {
  fetch(url) {
    const { origin, pathname } = new URL(url);
    if (origin !== ORIGIN) return null;

    // Match the page asset URLs in tests/conftest.py. The shell and Today also
    // load these two shared files through their own routes.
    if (PAGE_ASSET.test(pathname) || pathname === '/theme.css' || pathname === '/insights.js') {
      const name = pathname.replace(/^\/(?:static\/)?/, '');
      return readFile(path.join(ROOT, 'app', 'static', name));
    }
    return null;
  }
}

function installFetch(window, api, requests, errors) {
  window.fetch = async (input, init = {}) => {
    const request = {
      url: new URL(input, window.location.href),
      method: (init.method || 'GET').toUpperCase(),
      headers: new Headers(init.headers),
      body: init.body,
    };
    requests.push(request);

    let reply;
    try {
      reply = api(request);
      if (!reply) throw new Error(`Unexpected fetch: ${request.method} ${request.url.href}`);
    } catch (error) {
      errors.push(error);
      throw error;
    }

    if (reply.hang) return new Promise(() => {});
    if (reply.delay) await new Promise(resolve => window.setTimeout(resolve, reply.delay));
    if (reply.error) throw new window.TypeError(reply.error);
    const status = reply.status ?? 200;
    return reply.json === undefined ? new Response(null, { status }) : Response.json(reply.json, { status });
  };
}

/**
 * Boot a real page with an isolated DOM, storage and clock. `api` returns a
 * reply descriptor ({ json, status, delay, error, hang }) for each request.
 * Record requests in order and use `advance(ms)` to run timers and their
 * promise continuations. Delay is in milliseconds and error is a message.
 */
async function loadPage(t, page, { api, now = Date.UTC(2026, 0, 15, 12), storage = {}, query = '' }) {
  const requests = [];
  const errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on('jsdomError', error => errors.push(error));

  let clock;
  let loaded;
  const dom = new JSDOM(renderPage(page), {
    url: new URL(PAGE_PATHS[page] + query, ORIGIN).href,
    runScripts: 'dangerously',
    resources: new PageResources(),
    pretendToBeVisual: true,
    virtualConsole,
    beforeParse(window) {
      loaded = new Promise(resolve => window.addEventListener('load', resolve, { once: true }));
      clock = withGlobal(window).install({
        now,
        toFake: ['Date', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval',
          'requestAnimationFrame', 'cancelAnimationFrame', 'performance'],
      });
      window.matchMedia = media => ({ media, matches: false, addEventListener() {}, removeEventListener() {} });
      for (const [key, value] of Object.entries(storage)) window.localStorage.setItem(key, value);
      installFetch(window, api, requests, errors);
    },
  });

  function checkErrors() {
    if (errors.length) throw new AggregateError(errors.splice(0), `Browser errors on ${page}`);
  }

  t.after(() => {
    clock.uninstall();
    dom.window.close();
    checkErrors();
  });

  async function advance(ms) {
    await clock.tickAsync(ms);
    checkErrors();
  }

  await loaded;
  await advance(0);
  return { window: dom.window, document: dom.window.document, requests, advance };
}

module.exports = { loadPage };
