// Run with: node --test tests/night_narrative.test.cjs
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const runtime = readFileSync(resolve(__dirname, '..', 'app/static/pages/runtime.js'), 'utf8');
const source = readFileSync(resolve(__dirname, '..', 'app/static/pages/night.js'), 'utf8');

function load(now) {
  const ctx = {
    window: { owletO2: () => ({ warn: 90, critical: 86 }), addEventListener() {} },
    document: { getElementById: () => ({ addEventListener() {}, textContent: '', innerHTML: '' }) },
    localStorage: { getItem: () => null },
    fetch: () => new Promise(() => {}),   // boot() never finishes
    setTimeout, clearTimeout, setInterval: () => 0,
    Date: class extends Date {
      constructor(...args) { super(...(args.length ? args : [now])); }
      static now() { return now; }
    },
  };
  vm.runInNewContext(runtime, ctx);
  vm.runInNewContext(source, ctx);
  return ctx;
}

const BUCKET = 5 * 60;
const row = (t, extra = {}) => ({
  bucket_start: new Date(t).toISOString(), avg_oxygen_saturation: 97, min_oxygen_saturation: 96,
  avg_heart_rate: 120, sleep_seconds: BUCKET, deep_sleep_seconds: 0, light_sleep_seconds: BUCKET,
  awake_seconds: 0, offline_seconds: 0, measured_seconds: BUCKET, ...extra,
});

// A 7 PM -> 7 AM night that has ended.
const START = Date.UTC(2026, 6, 3, 19, 0);
const END = START + 12 * 3600e3;
const WIN = { start: new Date(START), end: new Date(END), inProgress: false };

test('six isolated hourly readings never read as "the whole way"', () => {
  const ctx = load(END + 3600e3);
  const buckets = [];
  for (let h = 0; h < 6; h++) {
    // One short burst of readings every other hour; the rest is unmeasured.
    // 400 s each clears the 30-minute "not enough readings" floor.
    buckets.push(row(START + h * 2 * 3600e3, { measured_seconds: 400 }));
  }
  const stats = ctx.nightStats(buckets, WIN);
  assert.equal(stats.coveredSec, 2400);
  assert.ok(stats.longestGap.sec > 30 * 60);
  const text = ctx.narrative(stats, [], false);
  assert.doesNotMatch(text, /the whole way/);
  assert.match(text, /Readings covered 40m of 12h 00m; the longest gap was/);
});

test('a fully covered night still says "the whole way"', () => {
  const ctx = load(END + 3600e3);
  const buckets = [];
  for (let t = START; t < END; t += BUCKET * 1000) buckets.push(row(t));
  const stats = ctx.nightStats(buckets, WIN);
  assert.equal(stats.coveredSec, 12 * 3600);
  assert.equal(stats.gaps.length, 0);
  assert.match(ctx.narrative(stats, [], false), /held steady the whole way/);
});

test('a 40-minute gap in a covered night is named, and listed in the legend', () => {
  const ctx = load(END + 3600e3);
  const buckets = [];
  const gapFrom = START + 3 * 3600e3, gapTo = gapFrom + 40 * 60e3;
  for (let t = START; t < END; t += BUCKET * 1000) {
    if (t >= gapFrom && t < gapTo) continue;
    buckets.push(row(t));
  }
  const stats = ctx.nightStats(buckets, WIN);
  assert.equal(stats.longestGap.sec, 40 * 60);
  const text = ctx.narrative(stats, [], false);
  assert.doesNotMatch(text, /the whole way/);
  assert.match(text, /longest gap was 40m/);
  assert.match(ctx.gapLegend(WIN, buckets), /Gaps over 15 min: /);
});

test('baby name is escaped in the narrative', () => {
  const ctx = load(END + 3600e3);
  vm.runInContext('deviceName = "<img src=x onerror=alert(1)>"', ctx);
  const buckets = [];
  for (let t = START; t < END; t += BUCKET * 1e3) buckets.push(row(t));
  const text = ctx.narrative(ctx.nightStats(buckets, WIN), [], false);
  assert.ok(!text.includes('<img'), text);
  assert.match(text, /&lt;img src=x onerror=alert\(1\)&gt;/);
});
