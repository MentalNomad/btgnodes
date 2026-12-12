'use strict';

const $ = id => document.getElementById(id);
const limit = 25;
let offset = 0;
let total = 0;
let nodeRequest = 0;
let snapshotId = null;
let nodesCurrent = false;
let historyAttempt;
let geometry = null;
let countryCounts = [];
let latestData = null;

function show(id, value) {
  $(id).textContent = value;
}

function cell(row, value) {
  const td = document.createElement('td');
  td.textContent = value == null || value === '' ? 'Unknown' : String(value);
  row.appendChild(td);
}

async function get(path) {
  const response = await fetch(path);
  if (!response.ok) throw new Error(`Request failed (${response.status})`);
  return response.json();
}

function counts(value) {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const entries = Object.entries(value);
    return entries.length ? entries.map(([key, count]) => `${key}: ${count}`).join(', ') : 'none';
  }
  return String(value);
}

function coverageSummary(coverage) {
  if (!coverage) return 'No coverage recorded';
  const parts = [];
  if (coverage.network) parts.push(coverage.network === 'mainnet' ? 'Mainnet' : `Controlled fixture (${coverage.network})`);
  if (coverage.enabled_transports) parts.push(`Enabled: ${coverage.enabled_transports.join(', ') || 'none'}`);
  if (coverage.unmeasured_transports) parts.push(`Unmeasured: ${coverage.unmeasured_transports.join(', ') || 'none'}`);
  if (coverage.attempted != null) parts.push(`Attempted: ${counts(coverage.attempted)}`);
  if (coverage.verified != null) parts.push(`Verified: ${counts(coverage.verified)}`);
  if (coverage.failures != null) parts.push(`Failures: ${counts(coverage.failures)}`);
  if (coverage.discovery_outcomes != null) parts.push(`Address discovery: ${counts(coverage.discovery_outcomes)}`);
  if (coverage.addrv2_negotiated != null) parts.push(`${coverage.addrv2_negotiated} negotiated addrv2`);
  if (coverage.address_messages != null) parts.push(`Address messages: ${Array.isArray(coverage.address_messages) ? coverage.address_messages.join(', ') || 'none' : counts(coverage.address_messages)}`);
  if (coverage.budget_limited) parts.push('Work budget reached');
  if (coverage.elapsed_seconds != null) parts.push(`${coverage.elapsed_seconds} seconds elapsed`);
  return parts.join(' · ') || 'Coverage details available';
}

function renderFreshness() {
  const snapshot = latestData?.snapshot;
  const attempt = latestData?.last_attempt;
  if (!snapshot) {
    show('age', 'No completed snapshot');
    show('freshness', attempt ? `No completed snapshot. Latest attempt: ${attempt.status}.` : 'No completed observation yet.');
    $('freshness').className = 'freshness warning';
    return;
  }
  const elapsed = Math.max(0, Date.now() - Date.parse(snapshot.finished_at));
  if (!Number.isFinite(elapsed)) {
    show('age', 'Age unavailable');
    show('freshness', 'Snapshot age unavailable.');
    $('freshness').className = 'freshness warning';
    return;
  }
  const minutes = Math.floor(elapsed / 60000);
  const age = minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
  show('age', `${age} old`);
  const interval = snapshot.coverage?.expected_interval_seconds;
  const overdue = typeof interval === 'number' && interval > 0 && elapsed > interval * 1000;
  // The store orders all attempts at microsecond precision, including successes.
  const newerIncomplete = attempt && attempt.status !== 'complete';
  const reasons = [];
  if (overdue) reasons.push('the expected observation interval has passed');
  if (newerIncomplete) reasons.push(`the newer attempt was ${attempt.status}`);
  if (reasons.length) {
    show('freshness', `Stale: ${reasons.join(' and ')}. Showing the last completed snapshot.`);
    $('freshness').className = 'freshness warning';
  } else if (!(typeof interval === 'number' && interval > 0)) {
    show('freshness', 'Age shown; no expected observation interval was recorded.');
    $('freshness').className = 'freshness';
  } else {
    show('freshness', 'Within the expected observation interval.');
    $('freshness').className = 'freshness';
  }
}

function renderBreakdown(name, rows) {
  const container = $(name + '-list');
  container.replaceChildren();
  if (!rows?.length) {
    container.textContent = 'No observations';
    return;
  }
  for (const entry of rows) {
    const line = document.createElement('div');
    const key = document.createElement('span');
    const count = document.createElement('b');
    line.className = 'break-row';
    key.textContent = entry.key ?? 'Unknown';
    count.textContent = entry.count.toLocaleString();
    line.append(key, count);
    container.appendChild(line);
  }
}

async function loadLatest() {
  const data = await get('/api/v1/latest');
  const updateDistribution = !latestData || data.snapshot?.id !== latestData.snapshot?.id;
  latestData = data;
  const snapshot = data.snapshot;
  snapshotId = snapshot?.id ?? null;
  show('total', snapshot ? data.total.toLocaleString() : '—');
  show('snapshot-id', snapshotId ?? '—');
  show('snapshot-time', snapshot ? `Finished ${snapshot.finished_at}` : 'No completed snapshot yet');
  show('attempt', data.last_attempt ? `${data.last_attempt.status} · ${data.last_attempt.finished_at}` : '—');
  const coverage = snapshot?.coverage ?? data.last_attempt?.coverage;
  show('coverage', coverageSummary(coverage));
  show('coverage-raw', coverage ? JSON.stringify(coverage, null, 2) : 'No coverage recorded');
  if (updateDistribution) {
    // Never show endpoints from the previous snapshot under a new total.
    offset = total = 0;
    $('nodes').replaceChildren();
    show('row-count', '—');
    show('page', '—');
    $('previous').disabled = $('next').disabled = true;
    nodesCurrent = false;
    countryCounts = data.breakdowns.country ?? [];
    for (const key of ['transport', 'country', 'asn']) renderBreakdown(key, data.breakdowns[key]);
    renderMap();
  }
  renderFreshness();
}

async function loadNodes() {
  const request = ++nodeRequest;
  nodesCurrent = false;
  const params = new URLSearchParams();
  for (const [key, value] of new FormData($('filters'))) {
    const term = value.trim();
    if (term) params.set(key, term);
  }
  params.set('limit', limit);
  params.set('offset', offset);
  let data;
  try {
    data = await get('/api/v1/nodes?' + params);
  } catch (e) {
    if (request === nodeRequest) show('table-status', e.message);
    return;
  }
  if (request !== nodeRequest) return;
  if (data.snapshot_id !== snapshotId) {
    // A filter or page request can cross publication. Reconcile the whole view once.
    if (!refreshing) return refresh();
    show('table-status', 'Snapshot changed while loading. Retrying on the next refresh.');
    return;
  }
  show('table-status', data.items.length ? '' : 'No endpoints match this view.');
  total = data.total;
  show('row-count', `${total.toLocaleString()} MATCHING ENDPOINTS`);
  show('page', `Page ${Math.floor(offset / limit) + 1}`);
  $('previous').disabled = offset === 0;
  $('next').disabled = offset + limit >= total;
  const body = $('nodes');
  body.replaceChildren();
  for (const n of data.items) {
    const tr = document.createElement('tr');
    const address = n.transport === 'ipv6' ? `[${n.address}]:${n.port}` : `${n.address}:${n.port}`;
    const version = [n.protocol_version, n.user_agent].filter(v => v != null).join(' · ');
    for (const value of [address, n.transport, n.country, n.asn, version, n.height, n.services]) cell(tr, value);
    body.appendChild(tr);
  }
  nodesCurrent = true;
}

async function loadHistory() {
  const body = $('history-rows');
  let rows;
  try {
    rows = await get('/api/v1/history?limit=100');
    if ((rows[0]?.id ?? null) !== (latestData.last_attempt?.id ?? null)) {
      throw new Error('Observation history changed while loading.');
    }
  } catch (e) {
    historyAttempt = undefined;
    body.replaceChildren();
    const tr = document.createElement('tr');
    cell(tr, `${e.message} Retrying on the next refresh.`);
    body.appendChild(tr);
    return;
  }
  body.replaceChildren();
  for (const h of rows) {
    const tr = document.createElement('tr');
    for (const value of [h.finished_at, h.status, h.total == null ? '—' : h.total, coverageSummary(h.coverage)]) cell(tr, value);
    body.appendChild(tr);
  }
  if (!rows.length) {
    const tr = document.createElement('tr');
    cell(tr, 'No observations recorded yet');
    body.appendChild(tr);
  }
  historyAttempt = rows[0]?.id ?? null;
}

$('filters').addEventListener('submit', e => {
  e.preventDefault();
  offset = 0;
  loadNodes();
});
$('previous').addEventListener('click', () => {
  offset = Math.max(0, offset - limit);
  loadNodes();
});
$('next').addEventListener('click', () => {
  if (offset + limit < total) {
    offset += limit;
    loadNodes();
  }
});

function renderMap() {
  if (!geometry) return;
  const svg = $('country-map');
  svg.replaceChildren();
  const counts = new Map(countryCounts.filter(x => x.key !== null).map(x => [String(x.key).toUpperCase(), x.count]));
  const maximum = Math.max(1, ...counts.values());
  for (const feature of geometry.features) {
    const code = feature.properties.iso_a2;
    const count = counts.get(code) ?? 0;
    const polygons = feature.geometry.type === 'Polygon' ? [feature.geometry.coordinates] : feature.geometry.type === 'MultiPolygon' ? feature.geometry.coordinates : [];
    const commands = [];
    for (const polygon of polygons) {
      for (const ring of polygon) {
        if (!ring.length) continue;
        commands.push(ring.map((point, i) => `${i ? 'L' : 'M'}${(point[0] + 180) * 2},${(90 - point[1]) * 2}`).join(' ') + ' Z');
      }
    }
    const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    path.setAttribute('d', commands.join(' '));
    path.setAttribute('fill-rule', 'evenodd');
    path.setAttribute('class', 'country-shape');
    path.setAttribute('fill', count ? `hsl(157 44% ${Math.round(78 - 48 * Math.sqrt(count / maximum))}%)` : '#cddbd0');
    const title = document.createElementNS('http://www.w3.org/2000/svg', 'title');
    title.textContent = `${feature.properties.name}: ${count} endpoints`;
    path.appendChild(title);
    if (code && count) {
      path.setAttribute('tabindex', '0');
      path.setAttribute('role', 'button');
      path.setAttribute('aria-label', `${feature.properties.name}: ${count} endpoints. Filter table.`);
      const select = () => {
        $('filters').elements.country.value = code;
        offset = 0;
        loadNodes();
        $('endpoints').scrollIntoView();
      };
      path.addEventListener('click', select);
      path.addEventListener('keydown', e => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          select();
        }
      });
    }
    svg.appendChild(path);
  }
  show('map-status', 'Select a shaded country to filter endpoints. Unmapped and unknown counts remain in the country table.');
}

get('/world.geojson').then(data => {
  geometry = data;
  renderMap();
}).catch(() => show('map-status', 'Map unavailable. Use the country table below.'));

let refreshing = false;
async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    await loadLatest();
    await Promise.all([
      !nodesCurrent && loadNodes(),
      historyAttempt !== (latestData.last_attempt?.id ?? null) && loadHistory(),
    ]);
  } catch {
    renderFreshness();
    const known = latestData ? $('freshness').textContent + ' ' : '';
    show('freshness', known + 'Refresh failed. Retrying in one minute.');
    $('freshness').className = 'freshness warning';
  } finally {
    refreshing = false;
  }
}

refresh();
setInterval(refresh, 60000);
