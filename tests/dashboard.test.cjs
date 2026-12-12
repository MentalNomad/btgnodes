'use strict';

// Run the shipped dashboard against a local DOM stub and controlled API replies.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {test} = require('node:test');
const {setImmediate} = require('node:timers/promises');
const {runInNewContext} = require('node:vm');
const source = readFileSync(join(__dirname, '../btgnodes/static/app.js'), 'utf8');

function element() {
  return {
    children: [],
    appendChild(child) { this.children.push(child); },
    replaceChildren() { this.children = []; },
    addEventListener(event, listener) { this[event] = listener; },
  };
}

async function dashboard() {
  const elements = new Map();
  function getElementById(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  }
  const ui = {get: getElementById, fail: new Set()};
  ui.publish = id => {
    ui.latest = {id, finished_at: '2026-01-01T00:00:00.000001Z', status: 'complete'};
    ui.attempt = ui.latest;
  };
  ui.publish('A');
  function fetch(path) {
    const route = path.split('?')[0].split('/').pop();
    if (ui.fail.has(route)) return {ok: false, status: 503};
    const data = {
      latest: {snapshot: ui.latest, last_attempt: ui.attempt, total: 1, breakdowns: {}},
      nodes: {snapshot_id: ui.latest.id, total: 1, items: [{address: ui.latest.id, port: 8338}]},
      history: [ui.attempt],
      'world.geojson': {features: []},
    };
    assert.ok(route in data);
    return {ok: true, json: () => data[route]};
  }
  runInNewContext(source, {
    document: {getElementById, createElement: element},
    fetch, URLSearchParams, FormData: class { *[Symbol.iterator]() {} },
    setInterval(callback) { ui.tick = callback; },
  });
  await setImmediate();
  return ui;
}

test('a failed endpoint refresh cannot leave old rows under a new total', async () => {
  const ui = await dashboard();
  const rows = ui.get('nodes').children;
  assert.equal(rows[0].children[0].textContent, 'A:8338');
  ui.publish('B');
  ui.fail.add('nodes');
  await ui.tick();
  assert.equal(ui.get('snapshot-id').textContent, 'B');
  assert.equal(ui.get('nodes').children.length, 0);
  assert.doesNotMatch(ui.get('row-count').textContent, /1 MATCHING/);
  assert.match(ui.get('table-status').textContent, /503/);
  ui.fail.clear();
  await ui.tick();
  assert.equal(ui.get('nodes').children[0].children[0].textContent, 'B:8338');
  assert.equal(ui.get('table-status').textContent, '');
});

test('a newer incomplete attempt marks data stale and failed history loads retry', async () => {
  const ui = await dashboard();
  ui.attempt = {id: 'gap', finished_at: '2026-01-01T00:00:00.000002Z', status: 'partial'};
  ui.fail.add('history');
  await ui.tick();
  assert.match(ui.get('freshness').textContent, /newer attempt was partial/);
  ui.fail.clear();
  await ui.tick();
  assert.equal(ui.get('history-rows').children[0].children[1].textContent, 'partial');
});

test('a filter crossing publication refreshes the header, endpoints and history', async () => {
  const ui = await dashboard();
  ui.publish('B');
  ui.latest.finished_at = '2026-01-02T00:00:00.000001Z';
  ui.get('filters').submit({preventDefault() {}});
  await setImmediate();
  assert.equal(ui.get('snapshot-id').textContent, 'B');
  assert.equal(ui.get('nodes').children[0].children[0].textContent, 'B:8338');
  assert.equal(ui.get('history-rows').children[0].children[0].textContent, ui.latest.finished_at);
});

test('restoring the prior database after a history error reloads its rows', async () => {
  const ui = await dashboard();
  ui.publish('B');
  ui.fail.add('history');
  await ui.tick();
  assert.match(ui.get('history-rows').children[0].children[0].textContent, /503/);
  ui.publish('A');
  ui.fail.clear();
  await ui.tick();
  assert.equal(ui.get('history-rows').children[0].children[0].textContent, ui.latest.finished_at);
});

test('a failed metadata refresh preserves the known reason for stale data', async () => {
  const ui = await dashboard();
  ui.attempt = {id: 'gap', finished_at: '2026-01-02T00:00:00.000002Z', status: 'failed'};
  await ui.tick();
  ui.fail.add('latest');
  await ui.tick();
  assert.match(ui.get('freshness').textContent, /newer attempt was failed.*Retrying/);
});
