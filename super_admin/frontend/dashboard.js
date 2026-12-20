// Super Admin Licensing Control Center — Unified Inspect Architecture
const el = id => document.getElementById(id);
const PAGE_SIZE = 20;
const POLL_INTERVAL = 30000;
const BASE_RETRY_DELAY = 2000;
const MAX_RETRIES = 5;

let csrf = '';
let currentView = 'overview';
let licenseOffset = 0;
let deviceOffset = 0;
let mobileOffset = 0;
let pollTimer = null;
let retryCount = 0;
let consecutiveFailures = 0;
let isRefreshing = false;
let queuedRefresh = false;
let refreshVersion = 0;
let lastSync = null;
let lastServerTime = null;
let heartbeatThreshold = 900;
let recentThreshold = 86400;
let lastDashboardData = null;

// Inspect state
let inspectState = {
  open: false,
  mode: 'license', // 'license' | 'unlinked_device'
  licenseId: null,
  deviceId: null,
  focusDeviceId: null,
  focusMobileId: null,
  tab: 'overview',
  originView: 'overview',
  data: null,
  selectedDesktopId: null,
  locationFilterMobileId: 'all',
  historyFilterCategory: 'all',
  version: 0,
};

// Pending modal targets
let pending = null;
let pendingRenew = null;
let pendingEdit = null;
let pendingArchive = null;
let pendingUnlink = null;
let pendingDeleteDevice = null;
let pendingAssignDevice = null;
let pendingRegenerateKey = null;
let renewTargetDate = null;
let renewExtensionDays = 30;

const VIEW_META_INFO = {
  overview: 'Overview',
  licenses: 'Customers & Licenses',
  devices: 'Devices',
  audit: 'Audit Trail',
};

const pad2 = n => String(n).padStart(2, '0');
const formatDateInput = d => `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;

function friendly(value) {
  return String(value || '')
    .toLowerCase()
    .replaceAll('_', ' ')
    .replace(/^\w/, c => c.toUpperCase());
}

function stamp(value) {
  return value
    ? new Date(value).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
    : 'Not recorded';
}

function stampExact(value) {
  return value
    ? new Date(value).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'medium' })
    : 'Not recorded';
}

function timeAgo(date, ref = new Date()) {
  if (!date) return '—';
  const sec = Math.floor((new Date(ref).getTime() - new Date(date).getTime()) / 1000);
  if (sec < 0) return 'just now';
  if (sec < 60) return `${sec}s ago`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min}m ago`;
  const hr = Math.floor(min / 60);
  if (hr < 24) return `${hr}h ago`;
  return `${Math.floor(hr / 24)}d ago`;
}

function expiryCountdown(expiresAt, status, ref = new Date()) {
  if (status === 'REVOKED') return 'Revoked';
  if (status === 'ARCHIVED') return 'Archived';
  if (!expiresAt) return '—';
  const diffDays = Math.ceil((new Date(expiresAt).getTime() - new Date(ref).getTime()) / 86400000);
  if (diffDays < 0) return `Expired ${Math.abs(diffDays)}d ago`;
  if (diffDays === 0) return 'Expires today';
  return `Expires in ${diffDays}d`;
}

function truncateId(id, len = 10) {
  const str = String(id || '');
  if (!str) return '—';
  return str.length > len ? `${str.slice(0, len)}…` : str;
}

function node(tag, text, cls) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (cls) item.className = cls;
  return item;
}

function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.classList.add('icon');
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS(svg.namespaceURI, 'use');
  use.setAttribute('href', '#i-' + name);
  svg.append(use);
  return svg;
}

function button(text, onClick, cls = 'secondary') {
  const b = document.createElement('button');
  b.type = 'button';
  b.className = cls;
  if (text != null) b.textContent = text;
  if (onClick) b.onclick = onClick;
  return b;
}

function badge(status, labelOverride = null) {
  const raw = String(status || 'unknown');
  return node('span', labelOverride || friendly(raw), 'badge ' + raw);
}

function copyControl(fullText, shortLen = 10) {
  const wrap = node('span', null, 'id-copy-wrap');
  const span = node('span', truncateId(fullText, shortLen), 'id-trunc mono');
  span.title = fullText;
  const copyBtn = node('button', null, 'copy-mini-btn');
  copyBtn.type = 'button';
  copyBtn.title = 'Copy full ID';
  copyBtn.setAttribute('aria-label', 'Copy ID');
  copyBtn.append(icon('copy'), node('span', 'Copy'));
  copyBtn.onclick = async e => {
    e.stopPropagation();
    try {
      await navigator.clipboard.writeText(fullText);
      const lbl = copyBtn.querySelector('span');
      if (lbl) lbl.textContent = 'Copied';
      setTimeout(() => { if (lbl) lbl.textContent = 'Copy'; }, 1600);
    } catch {
      prompt('Copy ID:', fullText);
    }
  };
  wrap.append(span, copyBtn);
  return wrap;
}

function mapsAnchor(lat, lng, label = 'Open in Maps') {
  const a = document.createElement('a');
  a.href = `https://www.google.com/maps?q=${encodeURIComponent(`${Number(lat).toFixed(6)},${Number(lng).toFixed(6)}`)}`;
  a.target = '_blank';
  a.rel = 'noopener noreferrer';
  a.className = 'maps-link';
  a.append(icon('map-pin'), node('span', label), icon('external'));
  return a;
}

function emptyRow(target, cols, message) {
  const tr = document.createElement('tr');
  const td = document.createElement('td');
  td.colSpan = cols;
  td.className = 'empty-state';
  td.textContent = message;
  tr.append(td);
  target.append(tr);
}

function updatePager(wrapId, labelId, prevId, nextId, offset, count, total) {
  const wrap = el(wrapId);
  const label = el(labelId);
  const prev = el(prevId);
  const next = el(nextId);
  if (!wrap) return;
  if (total <= PAGE_SIZE && offset === 0) {
    wrap.hidden = true;
    return;
  }
  wrap.hidden = false;
  label.textContent = total
    ? `Showing ${offset + 1}–${offset + count} of ${total.toLocaleString()}`
    : 'No records';
  prev.disabled = offset === 0;
  next.disabled = offset + count >= total;
}

function getDeviceActivity(d, refTime = lastServerTime || new Date(), hbSec = heartbeatThreshold, rcSec = recentThreshold) {
  if (d.activity_status === 'online' || d.activity === 'online') {
    return { status: 'Online', dot: 'green', detail: `Heartbeat within ${Math.round(hbSec / 60)}m` };
  }
  if (d.activity_status === 'recently_online' || d.activity === 'recently_online') {
    return { status: 'Recently seen', dot: 'amber', detail: `${timeAgo(d.last_seen, refTime)}` };
  }
  if (d.activity_status === 'offline' || d.activity === 'offline') {
    return { status: 'Offline', dot: 'muted', detail: `Last ${timeAgo(d.last_seen, refTime)}` };
  }
  if (!d.last_seen) return { status: 'Offline', dot: 'muted', detail: 'Never seen' };
  const diffSec = Math.max(0, (new Date(refTime).getTime() - new Date(d.last_seen).getTime()) / 1000);
  if (d.online || diffSec <= hbSec) return { status: 'Online', dot: 'green', detail: `Heartbeat within ${Math.round(hbSec / 60)}m` };
  if (diffSec <= rcSec) return { status: 'Recently seen', dot: 'amber', detail: timeAgo(d.last_seen, refTime) };
  return { status: 'Offline', dot: 'muted', detail: timeAgo(d.last_seen, refTime) };
}

async function api(path, body) {
  const init = {
    credentials: 'same-origin',
    headers: body !== undefined ? { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf } : {},
  };
  if (body !== undefined) {
    init.method = 'POST';
    init.body = JSON.stringify(body);
  }
  const response = await fetch('/admin' + path, init);
  if (response.status === 401) {
    location.assign('/admin/sign-in');
    throw new Error('Authentication required');
  }
  const text = await response.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { detail: text };
  }
  if (!response.ok) {
    throw new Error(data.detail || `Request failed (${response.status})`);
  }
  return data;
}

function setConnection(state, text) {
  const conn = el('connection');
  if (conn) conn.className = 'connection ' + state;
  if (el('connection-label')) el('connection-label').textContent = text;
}

// =========================================================================
// OVERFLOW MENUS (global close on outside click / Escape)
// =========================================================================
function closeAllMenus() {
  document.querySelectorAll('.overflow-menu').forEach(m => { m.hidden = true; });
  document.querySelectorAll('[aria-expanded="true"].overflow-trigger').forEach(b => b.setAttribute('aria-expanded', 'false'));
}
document.addEventListener('click', e => {
  if (!e.target.closest('.overflow-wrap')) {
    closeAllMenus();
  }
});

function createOverflowMenu(items) {
  const wrap = node('div', null, 'overflow-wrap');
  const trigger = node('button', null, 'secondary small-btn icon-only-btn overflow-trigger');
  trigger.type = 'button';
  trigger.setAttribute('aria-haspopup', 'menu');
  trigger.setAttribute('aria-expanded', 'false');
  trigger.setAttribute('aria-label', 'More actions');
  trigger.append(icon('more'));
  const menu = node('div', null, 'overflow-menu');
  menu.role = 'menu';
  menu.hidden = true;

  for (const item of items) {
    if (item.separator) {
      menu.append(node('div', null, 'overflow-sep'));
      continue;
    }
    const btn = node('button', item.label, `overflow-item${item.danger ? ' danger' : ''}`);
    btn.type = 'button';
    btn.role = 'menuitem';
    btn.onclick = e => {
      e.stopPropagation();
      closeAllMenus();
      item.onClick();
    };
    menu.append(btn);
  }

  trigger.onclick = e => {
    e.stopPropagation();
    const wasOpen = !menu.hidden;
    closeAllMenus();
    menu.hidden = wasOpen;
    trigger.setAttribute('aria-expanded', String(!wasOpen));
  };

  wrap.append(trigger, menu);
  return wrap;
}

// =========================================================================
// HASH ROUTING & SIDEBAR VIEW SWITCHING
// =========================================================================
function parseHash() {
  const raw = (location.hash || '#overview').replace(/^#/, '');
  if (raw.startsWith('inspect-device=')) {
    const [left, queryStr] = raw.split('?');
    const qs = new URLSearchParams(queryStr || '');
    return {
      kind: 'inspect_device',
      deviceId: decodeURIComponent(left.slice('inspect-device='.length)),
      tab: qs.get('tab') || 'desktop',
    };
  }
  if (raw.startsWith('inspect=')) {
    const parts = raw.split('&');
    const licId = decodeURIComponent(parts[0].slice('inspect='.length));
    const qs = new URLSearchParams(parts.slice(1).join('&'));
    return {
      kind: 'inspect_license',
      licenseId: licId,
      tab: qs.get('tab') || 'overview',
      focus: qs.get('focus') || null,
    };
  }
  if (raw === 'licenses' || raw === 'devices' || raw === 'audit' || raw === 'overview') {
    return { kind: 'view', view: raw };
  }
  return { kind: 'view', view: 'overview' };
}

function setHashForView(view) {
  const targetHash = `#${view}`;
  if (location.hash !== targetHash) {
    history.replaceState(null, '', targetHash);
  }
}

function setHashForInspect() {
  if (!inspectState.open) {
    setHashForView(currentView);
    return;
  }
  if (inspectState.mode === 'unlinked_device' && inspectState.deviceId) {
    const next = `#inspect-device=${encodeURIComponent(inspectState.deviceId)}`;
    if (location.hash !== next) history.replaceState(null, '', next);
    return;
  }
  if (inspectState.licenseId) {
    const params = new URLSearchParams();
    params.set('tab', inspectState.tab);
    if (inspectState.focusDeviceId || inspectState.focusMobileId) {
      params.set('focus', inspectState.focusDeviceId || inspectState.focusMobileId);
    }
    const next = `#inspect=${encodeURIComponent(inspectState.licenseId)}&${params.toString()}`;
    if (location.hash !== next) history.replaceState(null, '', next);
  }
}

function switchView(view, opts = {}) {
  if (!VIEW_META_INFO[view]) view = 'overview';
  currentView = view;
  document.querySelectorAll('.app-view').forEach(sec => {
    const active = sec.id === `view-${view}`;
    sec.hidden = !active;
    sec.classList.toggle('active', active);
  });
  document.querySelectorAll('.sidebar-nav .nav-link').forEach(link => {
    const isCurrent = link.dataset.view === view;
    link.classList.toggle('active', isCurrent);
    if (isCurrent) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });
  el('view-title').textContent = VIEW_META_INFO[view];
  updateTopbarMeta();
  closeNavigation();

  if (!opts.keepHash && !inspectState.open) {
    setHashForView(view);
  }
  if (opts.refreshNow) {
    refresh();
  }
}

function updateTopbarMeta() {
  const meta = el('view-meta');
  if (!meta) return;
  const hbMin = Math.max(1, Math.round(heartbeatThreshold / 60));
  if (lastSync) {
    const updated = lastSync.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    meta.textContent = `Last updated ${updated} · Online = heartbeat within ${hbMin}m`;
  } else {
    meta.textContent = 'Connecting to licensing API…';
  }
}

function closeNavigation() {
  el('sidebar')?.classList.remove('open');
  el('nav-backdrop')?.classList.remove('open');
  el('nav-toggle')?.setAttribute('aria-expanded', 'false');
}

el('nav-toggle').onclick = () => {
  const open = el('sidebar').classList.toggle('open');
  el('nav-backdrop').classList.toggle('open', open);
  el('nav-toggle').setAttribute('aria-expanded', String(open));
};
el('nav-backdrop').onclick = closeNavigation;

document.querySelectorAll('.sidebar-nav .nav-link, [data-nav]').forEach(link => {
  link.addEventListener('click', e => {
    e.preventDefault();
    const targetView = link.dataset.view || link.dataset.nav || 'overview';
    if (inspectState.open) closeInspectDrawer(true);
    switchView(targetView);
  });
});

el('overview-view-audit').onclick = () => switchView('audit');

// =========================================================================
// OVERVIEW RENDERING
// =========================================================================
function renderKpis(summary) {
  const container = el('summary');
  container.setAttribute('aria-busy', 'false');
  container.replaceChildren();

  const items = [
    {
      label: 'Active Licenses',
      val: summary.active_licenses ?? 0,
      sub: `${summary.total_licenses ?? summary.active_licenses ?? 0} total issued`,
      iconName: 'shield',
      cls: 'kpi-green',
      onClick: () => {
        el('license-status').value = 'ACTIVE';
        licenseOffset = 0;
        switchView('licenses', { refreshNow: true });
      },
    },
    {
      label: 'Desktops Online',
      val: `${summary.online ?? 0} / ${summary.total ?? 0}`,
      sub: `${summary.offline ?? 0} offline (> ${Math.round((summary.heartbeat_threshold_seconds || 900) / 60)}m)`,
      iconName: 'device',
      cls: 'kpi-cyan',
      onClick: () => {
        el('device-type').value = 'desktop';
        el('device-status').value = 'ONLINE';
        updateDeviceFilterVisibility();
        deviceOffset = 0;
        switchView('devices', { refreshNow: true });
      },
    },
    {
      label: 'Owner Mobiles',
      val: summary.mobile_approved ?? 0,
      sub: `${summary.mobile_pending ?? 0} pending · ${summary.mobile_total ?? 0} total`,
      iconName: 'mobile',
      cls: 'kpi-green',
      onClick: () => {
        el('device-type').value = 'mobile';
        el('device-status').value = 'all';
        updateDeviceFilterVisibility();
        mobileOffset = 0;
        switchView('devices', { refreshNow: true });
      },
    },
    {
      label: 'Awaiting Review',
      val: summary.new_alerts ?? 0,
      sub: 'New desktop installations',
      iconName: 'alert',
      cls: (summary.new_alerts || 0) > 0 ? 'kpi-amber' : '',
      onClick: () => {
        el('device-type').value = 'desktop';
        el('device-status').value = 'NEW';
        updateDeviceFilterVisibility();
        deviceOffset = 0;
        switchView('devices', { refreshNow: true });
      },
    },
    {
      label: 'Revoked / Expired',
      val: (summary.revoked_licenses ?? 0) + (summary.expired_licenses ?? 0),
      sub: `${summary.revoked ?? 0} revoked workstations`,
      iconName: 'archive',
      cls: ((summary.revoked_licenses ?? 0) + (summary.expired_licenses ?? 0)) > 0 ? 'kpi-red' : '',
      onClick: () => {
        el('license-status').value = 'REVOKED';
        licenseOffset = 0;
        switchView('licenses', { refreshNow: true });
      },
    },
  ];

  for (const item of items) {
    const card = node('button', null, `kpi-card ${item.cls}`);
    card.type = 'button';
    const head = node('div', null, 'kpi-head');
    head.append(node('span', item.label), icon(item.iconName));
    card.append(head, node('div', String(item.val), 'kpi-val'), node('div', item.sub, 'kpi-sub'));
    card.onclick = item.onClick;
    container.append(card);
  }

  // Exact matching sidebar counters
  if (el('nav-licenses')) el('nav-licenses').textContent = String(summary.total_licenses ?? 0);
  if (el('nav-devices')) el('nav-devices').textContent = String((summary.total ?? 0) + (summary.mobile_total ?? 0));
  const alertPill = el('nav-alerts');
  if (alertPill) {
    const alertCount = summary.new_alerts ?? 0;
    alertPill.textContent = String(alertCount);
    alertPill.hidden = alertCount <= 0;
  }
}

function renderAlertsPanel(alerts, pendingMobiles, totalAlerts) {
  const target = el('alerts');
  target.setAttribute('aria-busy', 'false');
  target.replaceChildren();

  const totalCount = (totalAlerts || 0) + (pendingMobiles?.length || 0);
  el('alert-count').textContent = String(totalCount);
  el('alert-count').className = `badge ${totalCount > 0 ? 'PENDING' : 'neutral'}`;

  for (const m of (pendingMobiles || []).slice(0, 4)) {
    const row = node('div', null, 'compact-row');
    const main = node('div', null, 'compact-row-main');
    const ico = node('span', null, 'compact-row-icon warn');
    ico.append(icon('mobile'));
    const txt = node('div', null, 'compact-row-text');
    txt.append(
      node('div', `${m.device_name || 'Owner Mobile'} · Pending approval`, 'compact-row-title'),
      node('div', `${m.customer || 'Shop'} · ${[m.manufacturer, m.device_model].filter(Boolean).join(' ') || 'Mobile'}`, 'compact-row-sub')
    );
    main.append(ico, txt);
    const actions = node('div', null, 'compact-row-actions');
    actions.append(button('Inspect', () => openInspectLicense(m.license_id, 'mobiles', { mobileId: m.mobile_id }), 'secondary small-btn'));
    row.append(main, actions);
    target.append(row);
  }

  for (const a of (alerts || []).slice(0, 6)) {
    const row = node('div', null, 'compact-row');
    const main = node('div', null, 'compact-row-main');
    const ico = node('span', null, 'compact-row-icon warn');
    ico.append(icon('device'));
    const txt = node('div', null, 'compact-row-text');
    txt.append(
      node('div', `${a.customer || 'Unassociated workstation'} · App v${a.app_version || '1.0.0'}`, 'compact-row-title'),
      node('div', `Detected ${stamp(a.first_seen)} · ${truncateId(a.device_id, 12)}`, 'compact-row-sub')
    );
    main.append(ico, txt);
    const actions = node('div', null, 'compact-row-actions');
    actions.append(
      button('Inspect', () => openInspectFromDesktop({ device_id: a.device_id, license_id: a.license_id }), 'secondary small-btn')
    );
    const ackBtn = button('Acknowledge', async () => {
      ackBtn.disabled = true;
      try {
        await api(`/alerts/${encodeURIComponent(a.id)}/acknowledge`, {});
        el('result').textContent = 'Installation alert acknowledged.';
        await refresh();
      } catch (err) {
        el('error').textContent = err.message;
      } finally {
        ackBtn.disabled = false;
      }
    }, 'secondary small-btn');
    actions.append(ackBtn);
    row.append(main, actions);
    target.append(row);
  }

  if (!target.children.length) {
    target.append(node('p', 'All installations reviewed.', 'empty-state'));
  }
}

function renderOverviewActivity(auditItems) {
  const target = el('overview-activity');
  target.replaceChildren();
  const meaningful = (auditItems || []).filter(a => !String(a.event || '').endsWith('_viewed')).slice(0, 8);
  if (!meaningful.length) {
    target.append(node('p', 'No recent access events.', 'empty-state'));
    return;
  }
  for (const a of meaningful) {
    const row = node('div', null, 'compact-row');
    const main = node('div', null, 'compact-row-main');
    const ev = String(a.event || '').toLowerCase();
    const icoCls = ev.includes('revok') || ev.includes('reject') || ev.includes('failed') ? 'danger' : '';
    const ico = node('span', null, `compact-row-icon ${icoCls}`);
    ico.append(icon(ev.includes('license') ? 'shield' : ev.includes('mobile') ? 'mobile' : 'device'));
    const txt = node('div', null, 'compact-row-text');
    txt.append(
      node('div', friendly(a.event), 'compact-row-title'),
      node('div', `${a.actor}${a.reason ? ' · ' + a.reason : ''}`, 'compact-row-sub')
    );
    main.append(ico, txt);
    const meta = node('span', timeAgo(a.created_at), 'section-meta');
    meta.title = stampExact(a.created_at);
    row.append(main, meta);
    target.append(row);
  }
}

// =========================================================================
// VIEW 2: CUSTOMERS & LICENSES TABLE
// =========================================================================
function renderLicensesTable(data) {
  const target = el('licenses');
  target.replaceChildren();
  const rows = data?.licenses || [];
  const total = data?.total ?? 0;
  el('license-total').textContent = `${total.toLocaleString()} license${total === 1 ? '' : 's'}`;

  for (const l of rows) {
    const tr = node('tr', null, 'clickable-row');
    tr.onclick = () => openInspectLicense(l.license_id, 'overview');

    const tdCust = node('td');
    const nameBtn = button(l.customer || 'Unnamed Customer', e => {
      e.stopPropagation();
      openInspectLicense(l.license_id, 'overview');
    }, 'text-button');
    const sub = node('div', null, 'cell-sub');
    sub.append(copyControl(l.license_id, 12));
    tdCust.append(nameBtn, sub);

    const tdStatus = node('td');
    tdStatus.append(badge(l.status));
    tdStatus.append(node('div', expiryCountdown(l.expires_at, l.status), 'cell-sub'));

    const tdDesktop = node('td');
    const ratio = l.max_devices ? Math.min(100, Math.round((l.authorized_devices / l.max_devices) * 100)) : 0;
    const cap = node('div', null, 'cap-row');
    const track = node('div', null, 'cap-track');
    const fill = node('div', null, `cap-fill${l.authorized_devices >= l.max_devices ? ' full' : ''}`);
    fill.style.width = `${ratio}%`;
    track.append(fill);
    cap.append(node('span', `${l.authorized_devices} / ${l.max_devices}`, 'mono'), track);
    tdDesktop.append(cap);

    const tdMob = node('td');
    const mApproved = l.mobile_authorized_count ?? 0;
    const mLimit = l.mobile_limit ?? 2;
    const mPending = l.mobile_pending_count ?? 0;
    tdMob.append(node('span', `${mApproved} / ${mLimit}`, 'mono'));
    if (mPending > 0) {
      tdMob.append(node('div', `${mPending} pending`, 'cell-sub'));
    }

    const tdSync = node('td');
    tdSync.textContent = l.last_synced_at ? timeAgo(l.last_synced_at) : 'Never synced';
    if (l.last_synced_at) tdSync.title = stampExact(l.last_synced_at);

    const tdAct = node('td', null, 'actions');
    const rowActs = node('div', null, 'row-actions');
    const inspectBtn = button('Inspect', e => {
      e.stopPropagation();
      openInspectLicense(l.license_id, 'overview');
    }, 'secondary small-btn');
    const isInactive = l.status === 'REVOKED' || l.status === 'ARCHIVED';
    const menuItems = [
      { label: 'Renew License', onClick: () => openRenewDialog(l) },
      { label: 'Edit Configuration', onClick: () => openEditLicenseDialog(l) },
      { label: 'Regenerate Key', onClick: () => openRegenerateKeyDialog(l) },
      { separator: true },
      { label: isInactive ? 'Reactivate License' : 'Revoke License', danger: !isInactive, onClick: () => confirmAction('licenses', l.license_id, isInactive, { label: l.customer }) },
    ];
    if (l.status !== 'ARCHIVED') {
      menuItems.push({ label: 'Archive License', danger: true, onClick: () => openArchiveDialog(l) });
    }
    rowActs.append(inspectBtn, createOverflowMenu(menuItems));
    tdAct.append(rowActs);

    tr.append(tdCust, tdStatus, tdDesktop, tdMob, tdSync, tdAct);
    target.append(tr);
  }

  if (!rows.length) {
    emptyRow(target, 6, 'No licenses match your search or filter.');
  }
  updatePager('licenses-pagination', 'licenses-page', 'licenses-previous', 'licenses-next', licenseOffset, rows.length, total);
}

// =========================================================================
// VIEW 3: UNIFIED DEVICES TABLE (DESKTOP + MOBILE)
// =========================================================================
function updateDeviceFilterVisibility() {
  const typeVal = el('device-type')?.value || 'all';
  if (el('mobile-location')) {
    el('mobile-location').hidden = typeVal !== 'mobile';
  }
}

function renderUnifiedDevicesTable(data) {
  const target = el('devices');
  target.replaceChildren();
  const typeFilter = el('device-type')?.value || 'all';
  const statusFilter = el('device-status')?.value || 'all';
  const searchVal = (el('device-search')?.value || '').trim().toLowerCase();
  const refTime = lastServerTime ? new Date(lastServerTime) : new Date();

  let rows = [];
  let totalCount = 0;

  if (typeFilter === 'desktop') {
    const devData = data.devices || { total: 0, devices: [] };
    totalCount = devData.total ?? 0;
    rows = (devData.devices || []).map(d => ({ kind: 'desktop', ts: d.last_seen, raw: d }));
    updatePager('devices-pagination', 'page', 'previous', 'next', deviceOffset, rows.length, totalCount);
  } else if (typeFilter === 'mobile') {
    const mobData = data.mobile_devices || { total: 0, mobile_devices: [] };
    totalCount = mobData.total ?? 0;
    rows = (mobData.mobile_devices || []).map(m => ({ kind: 'mobile', ts: m.last_seen, raw: m }));
    updatePager('devices-pagination', 'page', 'previous', 'next', mobileOffset, rows.length, totalCount);
  } else {
    // Combined deduplicated view
    const deskRaw = (data.devices?.devices || []).map(d => ({ kind: 'desktop', ts: d.last_seen, raw: d }));
    const mobRaw = (data.mobile_devices?.mobile_devices || []).map(m => ({ kind: 'mobile', ts: m.last_seen, raw: m }));
    const seen = new Set();
    const merged = [];
    for (const entry of [...deskRaw, ...mobRaw]) {
      const uid = `${entry.kind}:${entry.raw.device_id || entry.raw.mobile_id}`;
      if (seen.has(uid)) continue;
      seen.add(uid);
      if (statusFilter === 'ONLINE') {
        if (entry.kind === 'desktop' && !entry.raw.online) continue;
        if (entry.kind === 'mobile') continue;
      } else if (statusFilter === 'OFFLINE') {
        if (entry.kind === 'desktop' && entry.raw.online) continue;
        if (entry.kind === 'mobile') continue;
      }
      if (searchVal) {
        const haystack = JSON.stringify(entry.raw).toLowerCase();
        if (!haystack.includes(searchVal)) continue;
      }
      merged.push(entry);
    }
    merged.sort((a, b) => new Date(b.ts || 0).getTime() - new Date(a.ts || 0).getTime());
    rows = merged;
    const isUnfiltered = statusFilter === 'all' && !searchVal;
    totalCount = isUnfiltered
      ? ((data.summary?.total ?? data.devices?.total ?? 0) + (data.summary?.mobile_total ?? data.mobile_devices?.total ?? 0))
      : rows.length;
    el('devices-pagination').hidden = true;
  }

  el('device-total').textContent = `${totalCount.toLocaleString()} device${totalCount === 1 ? '' : 's'}`;

  for (const entry of rows) {
    if (entry.kind === 'desktop') {
      const d = entry.raw;
      const act = getDeviceActivity(d, refTime);
      const osName = d.device_info?.os?.product_name || `App v${d.app_version || '1.0.0'}`;
      const tr = node('tr', null, 'clickable-row');
      tr.onclick = () => openInspectFromDesktop(d);

      const tdDev = node('td');
      tdDev.append(node('div', osName, 'cell-primary'));
      const sub = node('div', null, 'cell-sub');
      sub.append(copyControl(d.device_id, 10));
      tdDev.append(sub);

      const tdType = node('td');
      const pill = node('span', null, 'badge neutral');
      pill.append(icon('device'), node('span', 'Desktop'));
      tdType.append(pill);

      const tdCust = node('td');
      if (d.license_id) {
        const cBtn = button(d.customer || 'Licensed Shop', e => {
          e.stopPropagation();
          openInspectLicense(d.license_id, 'desktop', { deviceId: d.device_id });
        }, 'text-button');
        const cSub = node('div', null, 'cell-sub');
        cSub.append(node('span', truncateId(d.license_id, 10), 'mono'));
        tdCust.append(cBtn, cSub);
      } else {
        tdCust.append(badge('UNLINKED', 'Unlinked'));
      }

      const tdConn = node('td');
      const connRow = node('div', null, 'cell-primary');
      connRow.style.display = 'flex';
      connRow.style.alignItems = 'center';
      connRow.style.gap = '7px';
      connRow.append(node('i', null, 'dot ' + act.dot), node('span', act.status));
      const ipSub = node('div', `${d.ip_address || 'No IP'} · ${timeAgo(d.last_seen, refTime)}`, 'cell-sub mono');
      tdConn.append(connRow, ipSub);

      const tdStatus = node('td');
      tdStatus.append(badge(d.effective_status));
      if (d.detection === 'NEW') {
        const revSub = node('div', 'Awaiting review', 'cell-sub');
        revSub.style.color = 'var(--amber)';
        tdStatus.append(revSub);
      }

      const tdAct = node('td', null, 'actions');
      const rowActs = node('div', null, 'row-actions');
      rowActs.append(button('Inspect', e => {
        e.stopPropagation();
        openInspectFromDesktop(d);
      }, 'secondary small-btn'));

      const menuItems = [];
      if (!d.license_id) {
        menuItems.push({ label: 'Authorize to License', onClick: () => openAssignDeviceDialog(d) });
      } else {
        menuItems.push({ label: 'Unlink from License', danger: true, onClick: () => openUnlinkDialog(d) });
      }
      const isRevoked = d.status === 'REVOKED';
      menuItems.push({
        label: isRevoked ? 'Reactivate Workstation' : 'Revoke Workstation',
        danger: !isRevoked,
        onClick: () => confirmAction('devices', d.device_id, isRevoked, { label: d.customer || d.device_id }),
      });
      menuItems.push({ separator: true });
      menuItems.push({ label: 'Delete Device Record', danger: true, onClick: () => openDeleteDeviceDialog(d) });
      rowActs.append(createOverflowMenu(menuItems));
      tdAct.append(rowActs);

      tr.append(tdDev, tdType, tdCust, tdConn, tdStatus, tdAct);
      target.append(tr);
    } else {
      const m = entry.raw;
      const tr = node('tr', null, 'clickable-row');
      tr.onclick = () => openInspectLicense(m.license_id, 'mobiles', { mobileId: m.mobile_id });

      const tdDev = node('td');
      tdDev.append(node('div', m.device_name || 'Owner Mobile', 'cell-primary'));
      const hwLabel = [m.manufacturer, m.device_model, m.app_version ? `v${m.app_version}` : ''].filter(Boolean).join(' · ') || 'Mobile client';
      const sub = node('div', `${hwLabel} · `, 'cell-sub');
      sub.append(copyControl(m.mobile_id, 8));
      tdDev.append(sub);

      const tdType = node('td');
      const pill = node('span', null, 'badge neutral');
      pill.append(icon('mobile'), node('span', 'Mobile'));
      tdType.append(pill);

      const tdCust = node('td');
      const cBtn = button(m.customer || 'Shop', e => {
        e.stopPropagation();
        openInspectLicense(m.license_id, 'mobiles', { mobileId: m.mobile_id });
      }, 'text-button');
      const cSub = node('div', `${m.connect_count ?? 1} connect${(m.connect_count ?? 1) === 1 ? '' : 's'}`, 'cell-sub');
      tdCust.append(cBtn, cSub);

      const tdConn = node('td');
      const locPrimary = m.last_lat != null && m.last_lng != null
        ? `${Number(m.last_lat).toFixed(4)}, ${Number(m.last_lng).toFixed(4)}`
        : (m.location_status_label || 'No location');
      tdConn.append(node('div', locPrimary, 'cell-primary mono'));
      tdConn.append(node('div', `${m.last_ip || m.ip_address || 'No IP'} · ${timeAgo(m.last_seen, refTime)}`, 'cell-sub'));

      const tdStatus = node('td');
      tdStatus.append(badge(m.status));
      if (m.revoked_fingerprint) {
        const fpWarn = node('div', 'Revoked fingerprint match', 'cell-sub');
        fpWarn.style.color = 'var(--red)';
        tdStatus.append(fpWarn);
      }

      const tdAct = node('td', null, 'actions');
      const rowActs = node('div', null, 'row-actions');
      rowActs.append(button('Inspect', e => {
        e.stopPropagation();
        openInspectLicense(m.license_id, 'mobiles', { mobileId: m.mobile_id });
      }, 'secondary small-btn'));

      const menuItems = [
        ...(m.status === 'pending' ? [{
          label: 'Approve Mobile',
          onClick: () => confirmAction('mobile-devices', m.mobile_id, true, { label: m.device_name || m.mobile_id, action: 'approve' }),
        }] : []),
        { label: 'Location History', onClick: () => openInspectLicense(m.license_id, 'location', { mobileId: m.mobile_id }) },
        { label: 'Bill Share Log', onClick: () => openInspectLicense(m.license_id, 'shares', { mobileId: m.mobile_id }) },
      ];
      if (m.status !== 'revoked') {
        menuItems.push({ separator: true });
        menuItems.push({
          label: 'Revoke Mobile',
          danger: true,
          onClick: () => confirmAction('mobile-devices', m.mobile_id, false, { label: m.device_name || m.mobile_id }),
        });
      }
      rowActs.append(createOverflowMenu(menuItems));
      tdAct.append(rowActs);

      tr.append(tdDev, tdType, tdCust, tdConn, tdStatus, tdAct);
      target.append(tr);
    }
  }

  if (!rows.length) {
    emptyRow(target, 6, 'No devices match your search or filter.');
  }
}

// =========================================================================
// VIEW 4: AUDIT TRAIL
// =========================================================================
function renderAuditList(events) {
  const container = el('audit');
  container.setAttribute('aria-busy', 'false');
  container.replaceChildren();
  const hideViews = el('audit-hide-views')?.checked ?? true;
  const filtered = (events || []).filter(a => {
    if (hideViews && String(a.event || '').toLowerCase().endsWith('_viewed')) return false;
    return true;
  });
  if (el('audit-total')) {
    el('audit-total').textContent = `${filtered.length} event${filtered.length === 1 ? '' : 's'}`;
  }
  if (!filtered.length) {
    container.append(node('p', 'No matching audit events recorded.', 'empty-state'));
    return;
  }
  for (const a of filtered) {
    const row = node('div', null, 'audit-row');
    const ico = node('span', null, 'audit-icon');
    const cat = a.category || 'desktop';
    ico.append(icon(cat === 'license' ? 'shield' : cat === 'mobile' ? 'mobile' : cat === 'security' ? 'alert' : 'device'));
    const body = node('div');
    const title = node('div', null, 'audit-row-title');
    title.append(node('strong', friendly(a.event)), node('span', friendly(cat), 'badge neutral'));
    const subParts = [`Actor: ${a.actor}`];
    if (a.device_id) subParts.push(`Target: ${truncateId(a.device_id, 14)}`);
    if (a.reason) subParts.push(a.reason);
    const sub = node('div', subParts.join(' · '), 'audit-row-sub');
    body.append(title, sub);
    const tm = node('time', stampExact(a.created_at), 'audit-time');
    row.append(ico, body, tm);
    container.append(row);
  }
}

// =========================================================================
// THE HEART — ONE INSPECT VIEW
// =========================================================================
function closeInspectDrawer(skipHashReset = false) {
  inspectState.open = false;
  inspectState.version++;
  closeAllMenus();
  const drawer = el('inspect-drawer');
  if (drawer?.open) drawer.close();
  if (!skipHashReset) {
    setHashForView(inspectState.originView || currentView);
  }
}

el('inspect-close').onclick = () => closeInspectDrawer();
el('inspect-back').onclick = () => closeInspectDrawer();
el('inspect-drawer').addEventListener('cancel', e => {
  e.preventDefault();
  closeInspectDrawer();
});

async function openInspectLicense(licenseId, tab = 'overview', focus = {}) {
  if (!licenseId) return;
  closeAllMenus();
  const version = ++inspectState.version;
  inspectState.open = true;
  inspectState.mode = 'license';
  inspectState.licenseId = licenseId;
  inspectState.deviceId = null;
  inspectState.focusDeviceId = focus.deviceId || null;
  inspectState.focusMobileId = focus.mobileId || null;
  inspectState.selectedDesktopId = focus.deviceId || null;
  inspectState.locationFilterMobileId = focus.mobileId || 'all';
  inspectState.tab = tab;
  inspectState.originView = currentView;
  setHashForInspect();

  const drawer = el('inspect-drawer');
  if (!drawer.open) drawer.showModal();
  el('inspect-back-label').textContent = `Back to ${VIEW_META_INFO[inspectState.originView] || 'Overview'}`;
  el('inspect-eyebrow').textContent = 'CUSTOMER LICENSE';
  el('inspect-title').textContent = 'Loading…';
  el('inspect-status-wrap').replaceChildren();
  el('inspect-sub-row').replaceChildren();
  el('inspect-body').replaceChildren(node('p', 'Loading license and device telemetry…', 'empty-state'));
  syncInspectTabs();

  try {
    const data = await api(`/licenses/${encodeURIComponent(licenseId)}/inspect`);
    if (version !== inspectState.version || !inspectState.open) return;
    inspectState.data = data;
    if (!inspectState.selectedDesktopId && data.desktop_devices?.length) {
      inspectState.selectedDesktopId = data.desktop_devices[0].device_id;
    }
    renderInspectDrawer();
  } catch (err) {
    if (version === inspectState.version) {
      el('inspect-body').replaceChildren(node('p', err.message || 'Failed to load inspect view.', 'empty-state error'));
    }
  }
}

async function openInspectFromDesktop(deviceObj) {
  if (deviceObj.license_id) {
    await openInspectLicense(deviceObj.license_id, 'desktop', { deviceId: deviceObj.device_id });
    return;
  }
  closeAllMenus();
  const version = ++inspectState.version;
  inspectState.open = true;
  inspectState.mode = 'unlinked_device';
  inspectState.licenseId = null;
  inspectState.deviceId = deviceObj.device_id;
  inspectState.tab = 'desktop';
  inspectState.originView = currentView;
  setHashForInspect();

  const drawer = el('inspect-drawer');
  if (!drawer.open) drawer.showModal();
  el('inspect-back-label').textContent = `Back to ${VIEW_META_INFO[inspectState.originView] || 'Devices'}`;
  el('inspect-eyebrow').textContent = 'UNLINKED WORKSTATION';
  el('inspect-title').textContent = 'Loading workstation…';
  el('inspect-body').replaceChildren(node('p', 'Loading workstation details…', 'empty-state'));
  syncInspectTabs();

  try {
    const [detail, hist] = await Promise.all([
      api(`/devices/${encodeURIComponent(deviceObj.device_id)}`),
      api(`/devices/${encodeURIComponent(deviceObj.device_id)}/history?limit=100`),
    ]);
    if (version !== inspectState.version || !inspectState.open) return;
    inspectState.data = {
      server_time: lastServerTime || new Date().toISOString(),
      heartbeat_threshold_seconds: heartbeatThreshold,
      recent_threshold_seconds: recentThreshold,
      license: null,
      desktop_devices: [detail],
      mobile_devices: [],
      locations: [],
      shares: [],
      history: (hist.events || []).map(ev => ({
        category: 'desktop',
        event: ev.event,
        actor: ev.actor,
        target_id: detail.device_id,
        detail: ev.reason || '',
        created_at: ev.created_at,
      })),
    };
    inspectState.selectedDesktopId = detail.device_id;
    renderInspectDrawer();
  } catch (err) {
    if (version === inspectState.version) {
      el('inspect-body').replaceChildren(node('p', err.message || 'Failed to load device.', 'empty-state error'));
    }
  }
}

el('inspect-refresh').onclick = async () => {
  if (!inspectState.open) return;
  if (inspectState.mode === 'license' && inspectState.licenseId) {
    await openInspectLicense(inspectState.licenseId, inspectState.tab, {
      deviceId: inspectState.selectedDesktopId,
      mobileId: inspectState.focusMobileId,
    });
  } else if (inspectState.deviceId) {
    await openInspectFromDesktop({ device_id: inspectState.deviceId, license_id: null });
  }
};

function syncInspectTabs() {
  const data = inspectState.data;
  const isUnlinked = inspectState.mode === 'unlinked_device';
  const counts = {
    desktop: data?.desktop_devices?.length ?? 0,
    mobiles: data?.mobile_devices?.length ?? 0,
    location: data?.locations?.length ?? 0,
    shares: data?.shares?.length ?? 0,
    history: data?.history?.length ?? 0,
  };
  document.querySelectorAll('#inspect-tabs .inspect-tab').forEach(btn => {
    const key = btn.dataset.tab;
    const baseLabel = friendly(key);
    btn.textContent = counts[key] !== undefined && data ? `${baseLabel} (${counts[key]})` : baseLabel;
    btn.classList.toggle('active', inspectState.tab === key);
    btn.setAttribute('aria-selected', String(inspectState.tab === key));
    if (isUnlinked) {
      btn.hidden = key !== 'desktop' && key !== 'history';
    } else {
      btn.hidden = false;
    }
  });
}

document.querySelectorAll('#inspect-tabs .inspect-tab').forEach(btn => {
  btn.onclick = () => {
    inspectState.tab = btn.dataset.tab;
    setHashForInspect();
    syncInspectTabs();
    renderInspectBody();
  };
});

function renderInspectDrawer() {
  const data = inspectState.data;
  if (!data) return;
  syncInspectTabs();

  const refTime = data.server_time ? new Date(data.server_time) : new Date();
  el('inspect-updated').textContent = `Updated ${new Date().toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit' })}`;

  const primaryBtn = el('inspect-primary-action');
  const overflowWrap = el('inspect-overflow-btn').parentElement;

  if (inspectState.mode === 'unlinked_device') {
    const d = data.desktop_devices[0];
    el('inspect-eyebrow').textContent = 'UNLINKED WORKSTATION';
    el('inspect-title').textContent = 'Unlinked Desktop Workstation';
    el('inspect-status-wrap').replaceChildren(badge(d.effective_status));
    const sub = el('inspect-sub-row');
    sub.replaceChildren(copyControl(d.device_id, 14), node('span', `App v${d.app_version || '1.0.0'}`), node('span', `IP ${d.ip_address || 'Not recorded'}`));

    primaryBtn.hidden = false;
    primaryBtn.textContent = 'Authorize to License';
    primaryBtn.onclick = () => openAssignDeviceDialog(d);

    const isRevoked = d.status === 'REVOKED';
    const menuItems = [
      { label: isRevoked ? 'Reactivate Workstation' : 'Revoke Workstation', danger: !isRevoked, onClick: () => confirmAction('devices', d.device_id, isRevoked, { label: d.device_id }) },
      { separator: true },
      { label: 'Delete Device Record', danger: true, onClick: () => openDeleteDeviceDialog(d) },
    ];
    overflowWrap.replaceWith(createOverflowMenuKeepIds(menuItems));
    renderInspectBody();
    return;
  }

  const lic = data.license;
  el('inspect-eyebrow').textContent = 'CUSTOMER LICENSE';
  el('inspect-title').textContent = lic.customer || 'Customer License';
  el('inspect-status-wrap').replaceChildren(
    badge(lic.status),
    node('span', expiryCountdown(lic.expires_at, lic.status, refTime), 'badge neutral')
  );
  const sub = el('inspect-sub-row');
  sub.replaceChildren(
    copyControl(lic.license_id, 14),
    node('span', `Expires ${stamp(lic.expires_at)}`),
    node('span', `Owner Sync: ${lic.last_synced_at ? timeAgo(lic.last_synced_at, refTime) : 'Never'}`)
  );

  primaryBtn.hidden = false;
  primaryBtn.textContent = 'Renew';
  primaryBtn.onclick = () => openRenewDialog(lic);

  const isInactive = lic.status === 'REVOKED' || lic.status === 'ARCHIVED';
  const menuItems = [
    { label: 'Edit Configuration', onClick: () => openEditLicenseDialog(lic) },
    { label: 'Regenerate Activation Key', onClick: () => openRegenerateKeyDialog(lic) },
    { label: 'Reset Connect Limit', onClick: () => confirmAction('licenses', lic.license_id, false, { label: lic.customer, action: 'reset-connect-limit' }) },
    { separator: true },
    { label: isInactive ? 'Reactivate License' : 'Revoke License', danger: !isInactive, onClick: () => confirmAction('licenses', lic.license_id, isInactive, { label: lic.customer }) },
  ];
  if (lic.status !== 'ARCHIVED') {
    menuItems.push({ label: 'Archive License', danger: true, onClick: () => openArchiveDialog(lic) });
  }
  overflowWrap.replaceWith(createOverflowMenuKeepIds(menuItems));
  renderInspectBody();
}

function createOverflowMenuKeepIds(items) {
  const wrap = createOverflowMenu(items);
  const btn = wrap.querySelector('button');
  btn.id = 'inspect-overflow-btn';
  const menu = wrap.querySelector('.overflow-menu');
  menu.id = 'inspect-overflow-menu';
  return wrap;
}

function renderInspectBody() {
  const body = el('inspect-body');
  const data = inspectState.data;
  if (!data) return;
  body.replaceChildren();
  const tab = inspectState.tab;
  const refTime = data.server_time ? new Date(data.server_time) : new Date();

  if (tab === 'overview') {
    const lic = data.license;
    const grid = node('div', null, 'inspect-summary-grid');
    grid.append(
      statBox('License Status', friendly(lic.status), expiryCountdown(lic.expires_at, lic.status, refTime)),
      statBox('Desktop Capacity', `${lic.authorized_devices} / ${lic.max_devices}`, `${data.desktop_devices.length} linked workstation${data.desktop_devices.length === 1 ? '' : 's'}`),
      statBox('Mobile Access', `${lic.mobile_authorized_count} / ${lic.mobile_limit}`, lic.mobile_pending_count ? `${lic.mobile_pending_count} pending approval` : 'All mobiles reviewed'),
      statBox('Owner Snapshot Sync', lic.last_synced_at ? timeAgo(lic.last_synced_at, refTime) : 'Never synced', lic.last_synced_at ? stampExact(lic.last_synced_at) : 'Waiting for desktop sync')
    );
    body.append(grid);

    // Linked desktops + mobiles cards (click jumps directly to its tab)
    body.append(node('div', `Linked Workstations (${data.desktop_devices.length})`, 'inspect-section-title'));
    if (!data.desktop_devices.length) {
      body.append(node('p', 'No desktop workstations linked yet.', 'empty-state'));
    } else {
      const dGrid = node('div', null, 'linked-cards-grid');
      for (const d of data.desktop_devices) {
        const act = getDeviceActivity(d, refTime, data.heartbeat_threshold_seconds, data.recent_threshold_seconds);
        const card = node('button', null, 'linked-summary-card');
        card.type = 'button';
        const head = node('div', null, 'linked-summary-head');
        const t = node('span', null, 'linked-summary-title');
        t.append(icon('device'), node('span', d.device_info?.os?.product_name || `Desktop (${truncateId(d.device_id, 8)})`));
        head.append(t, badge(d.effective_status));
        const meta1 = node('div', `${act.status} · IP ${d.ip_address || 'Not recorded'} · App v${d.app_version || '1.0.0'}`, 'linked-summary-meta');
        const meta2 = node('div', `Last heartbeat: ${stampExact(d.last_seen)}`, 'linked-summary-meta');
        card.append(head, meta1, meta2);
        card.onclick = () => {
          inspectState.selectedDesktopId = d.device_id;
          inspectState.tab = 'desktop';
          setHashForInspect();
          syncInspectTabs();
          renderInspectBody();
        };
        dGrid.append(card);
      }
      body.append(dGrid);
    }

    body.append(node('div', `Linked Mobile Devices (${data.mobile_devices.length})`, 'inspect-section-title'));
    if (!data.mobile_devices.length) {
      body.append(node('p', 'No mobiles connected yet.', 'empty-state'));
    } else {
      const mGrid = node('div', null, 'linked-cards-grid');
      for (const m of data.mobile_devices) {
        const card = node('button', null, 'linked-summary-card');
        card.type = 'button';
        const head = node('div', null, 'linked-summary-head');
        const t = node('span', null, 'linked-summary-title');
        t.append(icon('mobile'), node('span', m.device_name || 'Owner Mobile'));
        head.append(t, badge(m.status));
        const hw = [m.manufacturer, m.device_model, m.platform].filter(Boolean).join(' · ') || 'Mobile';
        const loc = m.last_lat != null ? `${Number(m.last_lat).toFixed(4)}, ${Number(m.last_lng).toFixed(4)}` : (m.location_status_label || 'No location');
        card.append(head, node('div', hw, 'linked-summary-meta'), node('div', `Last seen ${timeAgo(m.last_seen, refTime)} · Location: ${loc}`, 'linked-summary-meta'));
        card.onclick = () => {
          inspectState.focusMobileId = m.mobile_id;
          inspectState.tab = 'mobiles';
          setHashForInspect();
          syncInspectTabs();
          renderInspectBody();
        };
        mGrid.append(card);
      }
      body.append(mGrid);
    }
    return;
  }

  if (tab === 'desktop') {
    const desktops = data.desktop_devices || [];
    if (!desktops.length) {
      body.append(node('p', 'No desktop workstations linked to this license.', 'empty-state'));
      return;
    }
    if (desktops.length > 1) {
      const pills = node('div', null, 'selector-pills');
      for (const d of desktops) {
        const p = button(
          `${d.device_info?.os?.product_name || truncateId(d.device_id, 8)} (${friendly(d.effective_status)})`,
          () => {
            inspectState.selectedDesktopId = d.device_id;
            renderInspectBody();
          },
          `secondary small-btn selector-pill${d.device_id === inspectState.selectedDesktopId ? ' active' : ''}`
        );
        pills.append(p);
      }
      body.append(pills);
    }
    const d = desktops.find(x => x.device_id === inspectState.selectedDesktopId) || desktops[0];
    body.append(renderDesktopDetailTab(d, refTime, data.heartbeat_threshold_seconds || heartbeatThreshold));
    return;
  }

  if (tab === 'mobiles') {
    const mobiles = data.mobile_devices || [];
    if (!mobiles.length) {
      body.append(node('p', 'No mobiles connected yet.', 'empty-state'));
      return;
    }
    const active = mobiles.filter(m => m.status !== 'revoked');
    const revoked = mobiles.filter(m => m.status === 'revoked');

    if (active.length) {
      body.append(node('div', `Active & Pending Mobiles (${active.length})`, 'inspect-section-title'));
      for (const m of active) {
        body.append(renderMobileCard(m, data.license, refTime));
      }
    }
    if (revoked.length) {
      const div = node('div', null, 'section-divider');
      div.append(node('span', `Revoked Mobiles (${revoked.length})`));
      body.append(div);
      for (const m of revoked) {
        body.append(renderMobileCard(m, data.license, refTime));
      }
    }
    return;
  }

  if (tab === 'location') {
    const mobiles = data.mobile_devices || [];
    let locations = data.locations || [];
    if (mobiles.length > 1) {
      const filterRow = node('div', null, 'toolbar');
      const sel = document.createElement('select');
      const allOpt = document.createElement('option');
      allOpt.value = 'all';
      allOpt.textContent = 'All mobile devices';
      sel.append(allOpt);
      for (const m of mobiles) {
        const opt = document.createElement('option');
        opt.value = m.mobile_id;
        opt.textContent = `${m.device_name || 'Mobile'}${m.device_model ? ` (${m.device_model})` : ''}`;
        sel.append(opt);
      }
      sel.value = inspectState.locationFilterMobileId || 'all';
      sel.onchange = () => {
        inspectState.locationFilterMobileId = sel.value;
        renderInspectBody();
      };
      filterRow.append(sel, node('span', `${locations.length} total fixes recorded`, 'section-meta'));
      body.append(filterRow);
    }

    if (inspectState.locationFilterMobileId && inspectState.locationFilterMobileId !== 'all') {
      locations = locations.filter(l => l.mobile_device_id === inspectState.locationFilterMobileId);
    }

    if (!locations.length) {
      body.append(node('p', 'No foreground location fixes recorded yet.', 'empty-state'));
      return;
    }

    const latest = locations[0];
    const topStrip = node('div', null, 'detail-card');
    const topHead = node('div', null, 'detail-card-head');
    topHead.style.marginBottom = '0';
    topHead.style.paddingBottom = '0';
    topHead.style.borderBottom = '0';
    const left = node('div');
    left.append(
      node('div', `Latest Fix · ${latest.device_name || 'Mobile'} (${locations.length} recorded)`, 'cell-primary'),
      node('div', `${Number(latest.lat).toFixed(5)}, ${Number(latest.lng).toFixed(5)}${latest.accuracy_m != null ? ` · ±${Math.round(latest.accuracy_m)}m` : ''} · ${stampExact(latest.recorded_at)}`, 'cell-sub mono')
    );
    topHead.append(left, mapsAnchor(latest.lat, latest.lng, 'Open Latest in Maps'));
    topStrip.append(topHead);
    body.append(topStrip);

    const card = node('div', null, 'surface-card');
    const wrap = node('div', null, 'table-wrap');
    const tbl = document.createElement('table');
    tbl.innerHTML = '<thead><tr><th>Time</th><th>Mobile</th><th>Coordinates</th><th>Source &amp; IP</th><th class="col-actions">Map</th></tr></thead>';
    const tbody = document.createElement('tbody');
    for (const loc of locations) {
      const tr = document.createElement('tr');
      const acc = loc.accuracy_m != null ? ` (±${Math.round(loc.accuracy_m)}m)` : '';
      tr.append(
        node('td', `${stampExact(loc.recorded_at)}`),
        node('td', `${loc.device_name || 'Mobile'}${loc.device_model ? ` · ${loc.device_model}` : ''}`),
        node('td', `${Number(loc.lat).toFixed(5)}, ${Number(loc.lng).toFixed(5)}${acc}`, 'mono'),
        node('td', `${friendly(loc.source)} · ${loc.ip_address || '—'}`)
      );
      const tdMap = node('td', null, 'actions');
      tdMap.append(mapsAnchor(loc.lat, loc.lng, 'Open in Maps'));
      tr.append(tdMap);
      tbody.append(tr);
    }
    tbl.append(tbody);
    wrap.append(tbl);
    card.append(wrap);
    body.append(card);
    return;
  }

  if (tab === 'shares') {
    let shares = data.shares || [];
    if (!shares.length) {
      body.append(node('p', 'No bills shared from mobile yet.', 'empty-state'));
      return;
    }
    const card = node('div', null, 'surface-card');
    const wrap = node('div', null, 'table-wrap');
    const tbl = document.createElement('table');
    tbl.innerHTML = '<thead><tr><th>Bill No</th><th>Amount</th><th>Share Type</th><th>Mobile Device</th><th>Shared Time</th></tr></thead>';
    const tbody = document.createElement('tbody');
    for (const s of shares) {
      const tr = document.createElement('tr');
      tr.append(
        node('td', `#${s.bill_no || s.bill_id || '—'}`, 'mono'),
        node('td', `INR ${Number(s.amount || 0).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`, 'mono')
      );
      const tdType = node('td');
      tdType.append(badge('neutral', friendly(s.share_type)));
      tr.append(
        tdType,
        node('td', `${s.device_name || 'Mobile'}${s.device_model ? ` (${s.device_model})` : ''}`),
        node('td', stampExact(s.shared_at))
      );
      tbody.append(tr);
    }
    tbl.append(tbody);
    wrap.append(tbl);
    card.append(wrap);
    body.append(card);
    return;
  }

  if (tab === 'history') {
    let history = data.history || [];
    const filterRow = node('div', null, 'toolbar');
    const sel = document.createElement('select');
    for (const [val, lbl] of [['all', 'All events'], ['license', 'License events'], ['desktop', 'Desktop events'], ['mobile', 'Mobile events'], ['security', 'Security alerts']]) {
      const opt = document.createElement('option');
      opt.value = val;
      opt.textContent = lbl;
      sel.append(opt);
    }
    sel.value = inspectState.historyFilterCategory || 'all';
    sel.onchange = () => {
      inspectState.historyFilterCategory = sel.value;
      renderInspectBody();
    };
    if (inspectState.historyFilterCategory !== 'all') {
      history = history.filter(h => h.category === inspectState.historyFilterCategory);
    }
    filterRow.append(sel, node('span', `${history.length} event${history.length === 1 ? '' : 's'} (view/heartbeat noise excluded)`, 'section-meta'));
    body.append(filterRow);

    if (!history.length) {
      body.append(node('p', 'No activity events recorded for this selection.', 'empty-state'));
      return;
    }
    const card = node('div', null, 'surface-card');
    const list = node('div', null, 'audit-timeline');
    for (const h of history) {
      const row = node('div', null, 'audit-row');
      const ico = node('span', null, 'audit-icon');
      ico.append(icon(h.category === 'license' ? 'shield' : h.category === 'mobile' ? 'mobile' : h.category === 'security' ? 'alert' : 'device'));
      const col = node('div');
      const t = node('div', null, 'audit-row-title');
      t.append(node('strong', friendly(h.event)), node('span', friendly(h.category), 'badge neutral'));
      const parts = [`Actor: ${h.actor}`];
      if (h.detail) parts.push(h.detail);
      if (h.ip_address) parts.push(`IP ${h.ip_address}`);
      col.append(t, node('div', parts.join(' · '), 'audit-row-sub'));
      row.append(ico, col, node('time', stampExact(h.created_at), 'audit-time'));
      list.append(row);
    }
    card.append(list);
    body.append(card);
  }
}

function statBox(label, val, sub) {
  const box = node('div', null, 'inspect-stat-box');
  box.append(node('div', label, 'label'), node('div', val, 'val'), node('div', sub, 'sub'));
  return box;
}

function specItem(label, value, extraCls = '') {
  const item = node('div', null, 'spec-item');
  item.append(node('span', label, 'spec-label'), node('span', value || '—', `spec-val ${extraCls}`));
  return item;
}

function renderDesktopDetailTab(d, refTime, hbSec) {
  const wrap = node('div');
  wrap.style.display = 'flex';
  wrap.style.flexDirection = 'column';
  wrap.style.gap = '14px';

  const info = d.device_info || {};
  const os = info.os || {};
  const hw = info.hardware || {};
  const net = info.network || {};
  const sec = info.security || {};
  const sess = info.session || {};
  const rt = info.runtime || {};
  const pos = info.pos_peripherals || {};
  const integrity = info.integrity || {};
  const db = info.database || {};
  const diag = info.diagnostics || {};
  const hasTelemetry = Boolean(d.device_info && Object.keys(d.device_info).length > 0);
  const act = getDeviceActivity(d, refTime, hbSec);

  const isLowDisk = db.low_disk_warning === true || (db.disk_free_gb != null && db.disk_free_gb < 2) || (hw.disk?.free_gb != null && hw.disk.free_gb < 2);
  const diskFreeGb = db.disk_free_gb != null ? db.disk_free_gb : hw.disk?.free_gb;

  if (hasTelemetry && integrity.clock_rollback_detected) {
    const b = node('div', null, 'alert-strip');
    b.append(icon('alert'), node('span', `Clock tamper / rollback detected (${Math.round(integrity.clock_delta_seconds || 0)}s delta).`));
    wrap.append(b);
  }
  if (hasTelemetry && isLowDisk) {
    const b = node('div', null, 'alert-strip');
    b.append(icon('alert'), node('span', `Low root disk space: ${diskFreeGb != null ? diskFreeGb.toFixed(1) : '<2'} GB free.`));
    wrap.append(b);
  }

  // Identity + Actions Card
  const idCard = node('div', null, 'detail-card');
  const head = node('div', null, 'detail-card-head');
  const titleWrap = node('div', null, 'detail-card-title');
  const osName = os.product_name || (os.system ? `${os.system} ${os.release || ''}` : 'Windows Workstation');
  titleWrap.append(icon('device'), node('h3', osName), badge(d.effective_status));
  const actBadge = node('span', null, 'badge neutral');
  actBadge.append(node('i', null, 'dot ' + act.dot), node('span', `${act.status} (${act.detail})`));
  titleWrap.append(actBadge);

  const menuItems = [];
  if (!d.license_id) {
    menuItems.push({ label: 'Authorize to License', onClick: () => openAssignDeviceDialog(d) });
  } else {
    menuItems.push({ label: 'Unlink from License', danger: true, onClick: () => openUnlinkDialog(d) });
  }
  const isRevoked = d.status === 'REVOKED';
  menuItems.push({
    label: isRevoked ? 'Reactivate Workstation' : 'Revoke Workstation',
    danger: !isRevoked,
    onClick: () => confirmAction('devices', d.device_id, isRevoked, { label: d.customer || d.device_id }),
  });
  menuItems.push({ separator: true });
  menuItems.push({ label: 'Delete Device Record', danger: true, onClick: () => openDeleteDeviceDialog(d) });
  head.append(titleWrap, createOverflowMenu(menuItems));

  const grid = node('div', null, 'spec-grid');
  const devIdItem = node('div', null, 'spec-item');
  devIdItem.append(node('span', 'Device ID', 'spec-label'), copyControl(d.device_id, 18));
  grid.append(
    devIdItem,
    specItem('Primary IP & Hostname', `${d.ip_address || net.primary_ipv4 || 'Not recorded'}${net.hostname ? ` (${net.hostname})` : ''}`, 'mono'),
    specItem('App Version', `v${d.app_version || '1.0.0'}`),
    specItem('Workstation User', `${sess.username && sess.username !== 'unknown' ? sess.username : (d.customer || 'User')} · ${sess.session_type || 'Console'}`),
    specItem('Last Heartbeat', `${stampExact(d.last_seen)} (${timeAgo(d.last_seen, refTime)})`),
    specItem('First Registered / Activated', `${stamp(d.first_seen)} · ${d.first_activation ? stamp(d.first_activation) : 'Pending'}`),
    specItem('BIOS / Hardware Fingerprint', pos.bios_serial || hw.bios_serial || info.fingerprint_hash || 'Reported via telemetry', 'mono'),
    specItem('Telemetry Detection', d.detection === 'NEW' ? 'Awaiting admin review' : 'Reviewed')
  );
  idCard.append(head, grid);
  wrap.append(idCard);

  // Security Posture Card
  const secCard = node('div', null, 'detail-card');
  const secHead = node('div', null, 'detail-card-head');
  const secTitle = node('div', null, 'detail-card-title');
  secTitle.append(icon('shield'), node('h3', 'Security & Workstation Integrity'));
  secHead.append(secTitle);
  secCard.append(secHead);
  if (hasTelemetry) {
    const chips = node('div', null, 'chip-grid');
    chips.append(
      postureChip('Environment', integrity.is_vm ? `Virtual Machine (${integrity.vm_hypervisor || 'Detected'})` : 'Physical PC (Bare Metal)', integrity.is_vm ? 'warn' : 'ok'),
      postureChip('Clock Integrity', integrity.clock_rollback_detected ? `Tamper / Skew (${Math.round(integrity.clock_delta_seconds || 0)}s)` : 'Verified & Synchronized', integrity.clock_rollback_detected ? 'danger' : 'ok'),
      postureChip('Windows Firewall', sec.firewall_enabled !== false ? 'Active' : 'Disabled', sec.firewall_enabled !== false ? 'ok' : 'warn'),
      postureChip('Antivirus', (sec.antivirus || []).map(a => a.name).join(', ') || 'Defender / Active', 'ok'),
      postureChip('Concurrent Instances', (integrity.concurrent_instances || 1) > 1 ? `${integrity.concurrent_instances} active` : 'Single instance', (integrity.concurrent_instances || 1) > 1 ? 'warn' : 'ok'),
      postureChip('Privilege Level', sec.is_admin ? 'Administrator' : 'Standard User', 'ok')
    );
    secCard.append(chips);
  } else {
    secCard.append(node('p', 'Security posture will appear after the next desktop heartbeat.', 'empty-state'));
  }
  wrap.append(secCard);

  // Hardware, Printers & Storage Card (no sales activity, no raw JSON)
  const hwCard = node('div', null, 'detail-card');
  const hwHead = node('div', null, 'detail-card-head');
  const hwTitle = node('div', null, 'detail-card-title');
  hwTitle.append(icon('database'), node('h3', 'Hardware, Peripherals & Runtime'));
  hwHead.append(hwTitle);
  hwCard.append(hwHead);
  if (hasTelemetry) {
    const screenObj = pos.screen || hw.screen || {};
    const screenTxt = screenObj.resolution || (screenObj.width ? `${screenObj.width}x${screenObj.height}` : 'Unknown');
    const printers = (pos.printers || []).map(p => p.name + (p.is_pos_printer ? ' [POS]' : '')).join(', ') || 'None detected';
    const scanners = (pos.barcode_scanners || []).map(s => s.name || 'Scanner').join(', ') || (pos.has_barcode_scanner ? 'Generic HID Scanner' : 'None');
    const hwGrid = node('div', null, 'spec-grid');
    hwGrid.append(
      specItem('System OS & Arch', `${osName}${os.build_number ? ` (Build ${os.build_number})` : ''} · ${os.machine || '64-bit'}`),
      specItem('Display & Scaling', `${screenTxt}${screenObj.dpi_scaling_percent ? ` @ ${screenObj.dpi_scaling_percent}% DPI` : ''}`),
      specItem('Connected Printers', printers),
      specItem('Barcode Scanners', scanners),
      specItem('Local SQLite DB', `${db.db_size_mb != null ? `${db.db_size_mb.toFixed(1)} MB` : 'Not found'} · ${db.db_path || 'pharmacy.db'}`, 'mono'),
      specItem('Disk Free Space', diskFreeGb != null ? `${diskFreeGb.toFixed(1)} GB free / ${hw.disk?.total_gb || '—'} GB total` : '—'),
      specItem('Process RAM & PID', `${diag.process_ram_mb != null ? `${diag.process_ram_mb.toFixed(1)} MB` : '—'} (PID ${rt.process_id || rt.pid || '—'})`, 'mono'),
      specItem('Uptime & Startup', `${diag.process_uptime_formatted || '—'} · Startup ${diag.startup_seconds != null ? `${diag.startup_seconds.toFixed(2)}s` : '—'}`)
    );
    hwCard.append(hwGrid);
  } else {
    hwCard.append(node('p', 'Hardware & database diagnostics will appear after the next desktop heartbeat.', 'empty-state'));
  }
  wrap.append(hwCard);

  return wrap;
}

function postureChip(label, value, state = 'ok') {
  const chip = node('div', null, `posture-chip ${state}`);
  chip.append(node('span', label), node('strong', value));
  return chip;
}

function renderMobileCard(m, lic, refTime) {
  const isRevoked = m.status === 'revoked';
  const card = node('div', null, `mobile-card${isRevoked ? ' revoked-card' : ''}${m.mobile_id === inspectState.focusMobileId ? ' highlighted' : ''}`);

  const head = node('div', null, 'mobile-card-head');
  const titleWrap = node('div', null, 'detail-card-title');
  titleWrap.append(icon('mobile'), node('h3', m.device_name || 'Owner Mobile'), badge(m.status));
  if (lic && (lic.status === 'REVOKED' || lic.status === 'EXPIRED' || lic.status === 'ARCHIVED') && m.status === 'approved') {
    titleWrap.append(badge(lic.status, `Blocked (${friendly(lic.status)} License)`));
  }
  if (m.revoked_fingerprint) {
    titleWrap.append(badge('REVOKED', 'Revoked Fingerprint'));
  }
  head.append(titleWrap, copyControl(m.mobile_id, 12));
  card.append(head);

  const grid = node('div', null, 'spec-grid');
  const fpItem = node('div', null, 'spec-item');
  fpItem.append(node('span', 'Fingerprint Hash', 'spec-label'), m.fingerprint_hash ? copyControl(m.fingerprint_hash, 16) : node('span', 'Not reported (legacy app)', 'spec-val'));
  grid.append(
    specItem('Manufacturer & Model', [m.manufacturer, m.device_model].filter(Boolean).join(' · ') || 'Not reported'),
    specItem('Platform & OS', `${m.platform || 'mobile'}${m.os_version ? ` · OS ${m.os_version}` : ''}`),
    specItem('App Version / Build', m.app_version ? `v${m.app_version}${m.app_build ? ` (${m.app_build})` : ''}` : 'Old APK version'),
    fpItem,
    specItem('IP Address', m.last_ip || m.ip_address || 'Not recorded', 'mono'),
    specItem('Connect Count', `${m.connect_count ?? 1}`),
    specItem('First Seen', stamp(m.first_seen || m.created_at)),
    specItem('Last Seen', `${stampExact(m.last_seen)} (${timeAgo(m.last_seen, refTime)})`)
  );
  if (m.last_lat != null && m.last_lng != null) {
    const acc = m.location_accuracy_m != null ? ` (±${Math.round(m.location_accuracy_m)}m)` : '';
    grid.append(
      specItem('Last Location', `${Number(m.last_lat).toFixed(5)}, ${Number(m.last_lng).toFixed(5)}${acc}`, 'mono'),
      specItem('Location Recorded At', m.location_at ? `${stampExact(m.location_at)} (${timeAgo(m.location_at, refTime)})` : 'Recorded')
    );
  } else {
    grid.append(specItem('Location Status', m.location_status_label || 'Not shared'));
  }
  if (m.status_reason) {
    grid.append(specItem('Status Note', m.status_reason));
  }
  card.append(grid);

  const actions = node('div', null, 'mobile-card-actions');
  const leftActs = node('div');
  leftActs.style.display = 'flex';
  leftActs.style.gap = '8px';
  leftActs.style.flexWrap = 'wrap';
  if (m.status === 'pending') {
    leftActs.append(
      button('Approve Mobile', () => confirmAction('mobile-devices', m.mobile_id, true, { label: m.device_name || m.mobile_id, action: 'approve' }), 'primary small-btn')
    );
  }
  if (m.last_lat != null && m.last_lng != null) {
    leftActs.append(mapsAnchor(m.last_lat, m.last_lng, 'Open in Maps'));
  }
  leftActs.append(
    button('Location History', () => {
      inspectState.locationFilterMobileId = m.mobile_id;
      inspectState.tab = 'location';
      setHashForInspect();
      syncInspectTabs();
      renderInspectBody();
    }, 'secondary small-btn'),
    button('Shares', () => {
      inspectState.tab = 'shares';
      setHashForInspect();
      syncInspectTabs();
      renderInspectBody();
    }, 'secondary small-btn')
  );
  actions.append(leftActs);

  if (m.status !== 'revoked') {
    actions.append(
      createOverflowMenu([
        {
          label: 'Revoke Mobile',
          danger: true,
          onClick: () => confirmAction('mobile-devices', m.mobile_id, false, { label: m.device_name || m.mobile_id }),
        },
      ])
    );
  }
  card.append(actions);
  return card;
}

// =========================================================================
// POLLING & DASHBOARD DATA ORCHESTRATION
// =========================================================================
function scheduleNextPoll(delay = POLL_INTERVAL) {
  if (pollTimer) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  if (document.hidden) return;
  pollTimer = setTimeout(async () => {
    if (document.querySelector('dialog[open]:not(#inspect-drawer)')) {
      scheduleNextPoll(POLL_INTERVAL);
      return;
    }
    await refresh();
  }, delay);
}

async function refresh() {
  if (isRefreshing) {
    queuedRefresh = true;
    return;
  }
  isRefreshing = true;
  queuedRefresh = false;
  if (pollTimer) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  const version = ++refreshVersion;
  el('refresh').disabled = true;

  const devType = el('device-type')?.value || 'all';
  const rawDevStatus = el('device-status')?.value || 'all';
  let backendDevStatus = 'all';
  let backendActivity = 'all';
  let backendMobStatus = 'all';

  if (rawDevStatus === 'ACTIVE_OK') {
    backendDevStatus = 'AUTHORIZED';
    backendMobStatus = 'approved';
  } else if (rawDevStatus === 'PENDING') {
    backendDevStatus = 'PENDING';
    backendMobStatus = 'pending';
  } else if (rawDevStatus === 'REVOKED') {
    backendDevStatus = 'REVOKED';
    backendMobStatus = 'revoked';
  } else if (rawDevStatus === 'ONLINE') {
    backendActivity = 'online';
  } else if (rawDevStatus === 'OFFLINE') {
    backendActivity = 'offline';
  } else if (rawDevStatus === 'NEW' || rawDevStatus === 'EXPIRED' || rawDevStatus === 'UNLINKED') {
    backendDevStatus = rawDevStatus;
  }

  const devQ = el('device-search')?.value || '';
  const limitPerBucket = devType === 'all' ? 100 : PAGE_SIZE;

  const params = new URLSearchParams({
    device_offset: devType === 'desktop' ? deviceOffset : 0,
    device_limit: limitPerBucket,
    activity: backendActivity,
    device_status: backendDevStatus,
    device_q: devQ,
    license_offset: licenseOffset,
    license_limit: PAGE_SIZE,
    license_status: el('license-status')?.value || 'all',
    license_q: el('license-search')?.value || '',
    mobile_offset: devType === 'mobile' ? mobileOffset : 0,
    mobile_limit: limitPerBucket,
    mobile_status: backendMobStatus,
    mobile_location: el('mobile-location')?.value || 'all',
    mobile_q: devQ,
    audit_hide_views: String(el('audit-hide-views')?.checked ?? true),
    audit_category: el('audit-category')?.value || 'all',
    audit_q: el('audit-search')?.value || '',
    network_limit: 1,
  });

  try {
    const data = await api('/dashboard-data?' + params);
    if (version !== refreshVersion) return;

    lastDashboardData = data;
    if (data.me) {
      csrf = data.me.csrf_token || csrf;
      if (data.me.username) el('user').textContent = data.me.username;
      if (data.me.environment) el('environment').textContent = data.me.environment;
    }

    const summary = data.summary || {};
    heartbeatThreshold = summary.heartbeat_threshold_seconds || 900;
    recentThreshold = summary.recent_threshold_seconds || 86400;
    lastServerTime = data.devices?.server_time || new Date().toISOString();

    renderKpis(summary);
    renderAlertsPanel(
      data.alerts || [],
      (data.mobile_devices?.mobile_devices || []).filter(m => m.status === 'pending'),
      summary.new_alerts
    );
    renderOverviewActivity(data.audit || []);
    renderLicensesTable(data.licenses || { total: 0, licenses: [] });
    renderUnifiedDevicesTable(data);
    renderAuditList(data.audit || []);

    lastSync = new Date();
    retryCount = 0;
    consecutiveFailures = 0;
    el('error').textContent = '';
    updateTopbarMeta();
    setConnection('', 'API reachable');

    // Also silently keep open inspect view up to date before resolving refresh()
    if (inspectState.open && inspectState.mode === 'license' && inspectState.licenseId) {
      try {
        const insData = await api(`/licenses/${encodeURIComponent(inspectState.licenseId)}/inspect`);
        if (inspectState.open && inspectState.licenseId === insData.license?.license_id) {
          inspectState.data = insData;
          renderInspectDrawer();
        }
      } catch {
        // Ignore background inspect refresh errors
      }
    }

    scheduleNextPoll(POLL_INTERVAL);
  } catch (error) {
    consecutiveFailures += 1;
    if (consecutiveFailures >= 2 || lastSync === null) {
      el('error').textContent = error.message;
      setConnection('disconnected', 'Sync unavailable');
    } else {
      setConnection('pending', 'Reconnecting…');
    }
    const delay = retryCount < MAX_RETRIES ? Math.min(BASE_RETRY_DELAY * Math.pow(2, retryCount++), POLL_INTERVAL) : POLL_INTERVAL;
    scheduleNextPoll(delay);
  } finally {
    isRefreshing = false;
    if (version === refreshVersion) el('refresh').disabled = false;
    if (queuedRefresh) {
      queuedRefresh = false;
      refresh();
    }
  }
}

// =========================================================================
// EXISTING MODALS & SECURE MUTATION HANDLERS (AUTH + CSRF + CONFIRM)
// =========================================================================
function confirmAction(kind, id, reactivate, meta = null) {
  const action = kind === 'mobile-devices'
    ? (meta?.action === 'approve' || reactivate ? 'approve' : 'revoke')
    : (meta?.action === 'reset-connect-limit' ? 'reset-connect-limit' : (reactivate ? 'reactivate' : 'revoke'));
  pending = { kind, id, action, meta };
  if (kind === 'mobile-devices' && action === 'approve') {
    el('action-title').textContent = 'Approve Mobile Device';
    el('action-device').textContent = meta?.label ? `${meta.label} · ${id}` : id;
    el('action-description').textContent = 'Approves this pending owner phone immediately without waiting for desktop popup. Respects the 2-mobile limit per license.';
  } else if (kind === 'mobile-devices') {
    el('action-title').textContent = 'Revoke Mobile Device';
    el('action-device').textContent = meta?.label ? `${meta.label} · ${id}` : id;
    el('action-description').textContent = 'Immediately terminates this mobile session on its next API request. Re-connecting requires fresh desktop approval.';
  } else if (kind === 'licenses' && action === 'reset-connect-limit') {
    el('action-title').textContent = 'Reset Connect Rate Limit';
    el('action-device').textContent = meta?.label ? `${meta.label} · ${id}` : id;
    el('action-description').textContent = 'Clears mobile connect rate-limit blocks for this license and its known shop IPs so the owner can reconnect immediately.';
  } else {
    el('action-title').textContent = `${reactivate ? 'Reactivate' : 'Revoke'} ${kind === 'licenses' ? 'License' : 'Workstation'}`;
    el('action-device').textContent = meta?.label ? `${meta.label} · ${id}` : id;
    el('action-description').textContent = reactivate
      ? 'Restores access on the next signed validation. Individually revoked devices remain revoked.'
      : `Access locks ${kind === 'licenses' ? 'across all linked workstations and mobiles' : 'for this workstation'} on next validation.`;
  }
  el('reason').value = '';
  el('confirm').checked = false;
  el('action-error').textContent = '';
  el('apply').className = (action === 'reactivate' || action === 'approve' || action === 'reset-connect-limit') ? 'primary' : 'danger';
  el('confirmation').showModal();
  el('reason').focus();
}

el('action').onsubmit = async event => {
  event.preventDefault();
  el('apply').disabled = true;
  el('cancel').disabled = true;
  try {
    const match = pending.kind === 'licenses'
      ? { confirmed_license_id: pending.id }
      : pending.kind === 'mobile-devices'
        ? { confirmed_mobile_id: pending.id }
        : { confirmed_device_id: pending.id };
    const result = await api(`/${pending.kind}/${encodeURIComponent(pending.id)}/${pending.action}`, {
      confirm: el('confirm').checked,
      ...match,
      reason: el('reason').value,
    });
    el('confirmation').close();
    await refresh();
    el('result').textContent = result.message;
  } catch (error) {
    el('action-error').textContent = error.message;
  } finally {
    el('apply').disabled = false;
    el('cancel').disabled = false;
  }
};
el('cancel').onclick = () => el('confirmation').close();

// Issue License
el('open-issue-license').onclick = () => {
  el('issue-customer').value = '';
  el('issue-notes').value = '';
  el('issue-error').style.display = 'none';
  el('issue-max-devices').value = '1';
  const today = new Date();
  const nextYear = new Date(today);
  nextYear.setFullYear(today.getFullYear() + 1);
  el('issue-expiry').min = formatDateInput(today);
  el('issue-expiry').value = formatDateInput(nextYear);
  el('issue-dialog').showModal();
  el('issue-customer').focus();
};
el('issue-cancel').onclick = () => el('issue-dialog').close();
el('issue-dismiss').onclick = () => el('issue-dialog').close();

el('issue-form').onsubmit = async event => {
  event.preventDefault();
  const customer = el('issue-customer').value.trim();
  const expiryVal = el('issue-expiry').value;
  const expiryDate = new Date(expiryVal + 'T23:59:59Z');
  const maxDevices = parseInt(el('issue-max-devices').value, 10);
  if (!customer || !expiryVal || isNaN(expiryDate.getTime()) || expiryDate <= new Date() || isNaN(maxDevices) || maxDevices < 1) {
    el('issue-error').textContent = 'Please provide a valid customer, future expiry date, and device capacity.';
    el('issue-error').style.display = 'block';
    return;
  }
  el('issue-error').style.display = 'none';
  el('issue-submit').disabled = true;
  try {
    const result = await api('/licenses/issue', {
      customer,
      expires_at: expiryDate.toISOString(),
      max_devices: maxDevices,
      notes: el('issue-notes').value.trim(),
    });
    el('issue-dialog').close();
    el('generated-key-input').value = result.activation_key;
    el('issued-customer').textContent = result.customer;
    el('issued-license-id').textContent = result.license_id;
    el('issued-expires').textContent = stamp(result.expires_at);
    el('issued-devices').textContent = `${result.max_devices} workstation${result.max_devices > 1 ? 's' : ''}`;
    el('copy-btn-text').textContent = 'Copy Key';
    el('copy-feedback').textContent = '';
    el('success-key-dialog').showModal();
    await refresh();
  } catch (error) {
    el('issue-error').textContent = error.message;
    el('issue-error').style.display = 'block';
  } finally {
    el('issue-submit').disabled = false;
  }
};
el('copy-key-btn').onclick = async () => {
  const key = el('generated-key-input').value;
  if (!key) return;
  try {
    await navigator.clipboard.writeText(key);
    el('copy-btn-text').textContent = 'Copied!';
    el('copy-feedback').textContent = 'Activation key copied to clipboard.';
  } catch {
    el('generated-key-input').select();
    el('copy-feedback').textContent = 'Select and copy the key manually.';
  }
};
el('success-key-close').onclick = () => el('success-key-dialog').close();
el('success-done-btn').onclick = () => el('success-key-dialog').close();
el('success-key-dialog').addEventListener('close', () => { el('generated-key-input').value = ''; });

// Renew License
function applyRenewPreset(days) {
  if (!pendingRenew) return;
  const isExpired = pendingRenew.status === 'EXPIRED' || (pendingRenew.expires_at && new Date(pendingRenew.expires_at).getTime() <= Date.now());
  const baseDate = isExpired || !pendingRenew.expires_at ? new Date() : new Date(pendingRenew.expires_at);
  const newDate = new Date(baseDate.getTime() + days * 86400 * 1000);
  el('renew-custom-date').value = formatDateInput(newDate);
  ['30', '90', '365'].forEach(d => el('renew-preset-' + d)?.classList.toggle('active', parseInt(d, 10) === days));
  renewTargetDate = newDate;
  renewExtensionDays = days;
  el('renew-preview-text').textContent = `${stamp(pendingRenew.expires_at)} -> ${stamp(newDate)}`;
}
function openRenewDialog(license) {
  pendingRenew = license;
  el('renew-license-id').textContent = license.license_id;
  el('renew-customer-name').textContent = license.customer || 'Unknown';
  el('renew-current-expiry').textContent = stamp(license.expires_at);
  el('renew-reason').value = '';
  el('renew-confirm').checked = false;
  el('renew-error').style.display = 'none';
  el('renew-custom-date').min = formatDateInput(new Date());
  applyRenewPreset(30);
  el('renew-dialog').showModal();
  el('renew-reason').focus();
}
for (const days of [30, 90, 365]) {
  el('renew-preset-' + days).onclick = () => applyRenewPreset(days);
}
el('renew-custom-date').oninput = () => {
  if (!pendingRenew) return;
  ['30', '90', '365'].forEach(d => el('renew-preset-' + d)?.classList.remove('active'));
  renewExtensionDays = null;
  const val = el('renew-custom-date').value;
  if (!val) {
    renewTargetDate = null;
    el('renew-preview-text').textContent = 'Select a valid date';
    return;
  }
  renewTargetDate = new Date(val + 'T23:59:59Z');
  el('renew-preview-text').textContent = `${stamp(pendingRenew.expires_at)} -> ${stamp(renewTargetDate)}`;
};
el('renew-cancel').onclick = () => el('renew-dialog').close();
el('renew-form').onsubmit = async event => {
  event.preventDefault();
  if (!pendingRenew || !renewTargetDate || renewTargetDate <= new Date()) {
    el('renew-error').textContent = 'Select a valid future expiration date.';
    el('renew-error').style.display = 'block';
    return;
  }
  el('renew-error').style.display = 'none';
  el('renew-submit').disabled = true;
  try {
    const payload = {
      confirm: true,
      confirmed_license_id: pendingRenew.license_id,
      expires_at: renewTargetDate.toISOString(),
      reason: el('renew-reason').value.trim(),
    };
    if (renewExtensionDays) payload.extension_days = renewExtensionDays;
    const result = await api(`/licenses/${encodeURIComponent(pendingRenew.license_id)}/renew`, payload);
    el('renew-dialog').close();
    await refresh();
    el('result').textContent = result.message || 'License renewed successfully.';
  } catch (error) {
    el('renew-error').textContent = error.message;
    el('renew-error').style.display = 'block';
  } finally {
    el('renew-submit').disabled = false;
  }
};

// Edit License
function openEditLicenseDialog(license) {
  pendingEdit = license;
  el('edit-license-id').textContent = license.license_id;
  el('edit-license-status').textContent = friendly(license.status);
  el('edit-license-status').className = 'badge ' + license.status;
  el('edit-customer-name').value = license.customer || '';
  el('edit-max-devices').value = license.max_devices;
  el('edit-expiry-date').value = license.expires_at ? license.expires_at.slice(0, 10) : '';
  el('edit-license-reason').value = '';
  el('edit-license-confirm').checked = false;
  el('edit-license-error').style.display = 'none';
  el('edit-license-dialog').showModal();
  el('edit-customer-name').focus();
}
el('edit-license-cancel').onclick = () => el('edit-license-dialog').close();
el('edit-license-form').onsubmit = async event => {
  event.preventDefault();
  if (!pendingEdit) return;
  const expiryDate = new Date(el('edit-expiry-date').value + 'T23:59:59Z');
  if (isNaN(expiryDate.getTime()) || expiryDate <= new Date()) {
    el('edit-license-error').textContent = 'Expiration date must be in the future.';
    el('edit-license-error').style.display = 'block';
    return;
  }
  el('edit-license-error').style.display = 'none';
  el('edit-license-submit').disabled = true;
  try {
    const result = await api(`/licenses/${encodeURIComponent(pendingEdit.license_id)}/edit`, {
      confirm: true,
      confirmed_license_id: pendingEdit.license_id,
      customer_name: el('edit-customer-name').value.trim(),
      max_devices: parseInt(el('edit-max-devices').value, 10),
      expires_at: expiryDate.toISOString(),
      reason: el('edit-license-reason').value.trim(),
    });
    el('edit-license-dialog').close();
    await refresh();
    el('result').textContent = result.message || 'License updated.';
  } catch (error) {
    el('edit-license-error').textContent = error.message;
    el('edit-license-error').style.display = 'block';
  } finally {
    el('edit-license-submit').disabled = false;
  }
};

// Archive License
function openArchiveDialog(license) {
  pendingArchive = license;
  el('archive-license-id').textContent = license.license_id;
  el('archive-customer-name').textContent = license.customer || 'Unknown';
  el('archive-reason').value = '';
  el('archive-confirm').checked = false;
  el('archive-error').style.display = 'none';
  el('archive-license-dialog').showModal();
  el('archive-reason').focus();
}
el('archive-cancel').onclick = () => el('archive-license-dialog').close();
el('archive-license-form').onsubmit = async event => {
  event.preventDefault();
  if (!pendingArchive) return;
  el('archive-submit').disabled = true;
  try {
    const result = await api(`/licenses/${encodeURIComponent(pendingArchive.license_id)}/archive`, {
      confirm: true,
      confirmed_license_id: pendingArchive.license_id,
      reason: el('archive-reason').value.trim(),
    });
    el('archive-license-dialog').close();
    await refresh();
    el('result').textContent = result.message || 'License archived.';
  } catch (error) {
    el('archive-error').textContent = error.message;
    el('archive-error').style.display = 'block';
  } finally {
    el('archive-submit').disabled = false;
  }
};

// Unlink & Delete Device
function openUnlinkDialog(d) {
  pendingUnlink = d;
  el('unlink-device-id').textContent = d.device_id;
  el('unlink-customer').textContent = d.customer ? `${d.customer} (${truncateId(d.license_id, 8)})` : 'Linked License';
  el('unlink-reason').value = '';
  el('unlink-confirm').checked = false;
  el('unlink-error').style.display = 'none';
  el('unlink-device-dialog').showModal();
  el('unlink-reason').focus();
}
el('unlink-cancel').onclick = () => el('unlink-device-dialog').close();
el('unlink-device-form').onsubmit = async event => {
  event.preventDefault();
  if (!pendingUnlink) return;
  el('unlink-submit').disabled = true;
  try {
    const result = await api(`/devices/${encodeURIComponent(pendingUnlink.device_id)}/unlink`, {
      confirm: true,
      confirmed_device_id: pendingUnlink.device_id,
      reason: el('unlink-reason').value.trim(),
    });
    el('unlink-device-dialog').close();
    await refresh();
    el('result').textContent = result.message || 'Device unlinked.';
  } catch (error) {
    el('unlink-error').textContent = error.message;
    el('unlink-error').style.display = 'block';
  } finally {
    el('unlink-submit').disabled = false;
  }
};

function openDeleteDeviceDialog(d) {
  pendingDeleteDevice = d;
  el('delete-device-id').textContent = d.device_id;
  el('delete-device-customer').textContent = d.customer ? `${d.customer}` : 'Unassociated';
  el('delete-device-reason').value = '';
  el('delete-device-confirm').checked = false;
  el('delete-device-error').style.display = 'none';
  el('delete-device-dialog').showModal();
  el('delete-device-reason').focus();
}
el('delete-device-cancel').onclick = () => el('delete-device-dialog').close();
el('delete-device-form').onsubmit = async event => {
  event.preventDefault();
  if (!pendingDeleteDevice) return;
  el('delete-device-submit').disabled = true;
  try {
    const result = await api(`/devices/${encodeURIComponent(pendingDeleteDevice.device_id)}/delete`, {
      confirm: true,
      confirmed_device_id: pendingDeleteDevice.device_id,
      reason: el('delete-device-reason').value.trim(),
    });
    el('delete-device-dialog').close();
    if (inspectState.open && inspectState.deviceId === pendingDeleteDevice.device_id) {
      closeInspectDrawer();
    }
    await refresh();
    el('result').textContent = result.message || 'Device deleted.';
  } catch (error) {
    el('delete-device-error').textContent = error.message;
    el('delete-device-error').style.display = 'block';
  } finally {
    el('delete-device-submit').disabled = false;
  }
};

// Authorize Device
async function openAssignDeviceDialog(d) {
  pendingAssignDevice = d;
  el('assign-device-id-input').value = d?.device_id || '';
  el('assign-device-id-input').readOnly = Boolean(d?.device_id);
  el('assign-device-ip').textContent = d?.ip_address || 'Will capture on next heartbeat';
  el('assign-device-status').textContent = d ? 'Existing Workstation' : 'Pre-authorize New Device';
  el('assign-device-reason').value = '';
  el('assign-device-error').style.display = 'none';
  el('assign-device-dialog').showModal();

  const select = el('assign-device-license-select');
  select.innerHTML = '<option value="">Loading active licenses…</option>';
  try {
    const res = await api('/licenses?status=ACTIVE&limit=200');
    const available = (res.licenses || []).filter(l => l.authorized_devices < l.max_devices);
    select.innerHTML = '';
    if (!available.length) {
      select.innerHTML = '<option value="">No active licenses with free seats</option>';
      el('assign-device-submit').disabled = true;
      return;
    }
    for (const l of available) {
      const opt = document.createElement('option');
      opt.value = l.license_id;
      opt.textContent = `${l.customer} (${l.authorized_devices}/${l.max_devices} seats · Exp ${new Date(l.expires_at).toLocaleDateString()})`;
      select.append(opt);
    }
    el('assign-device-submit').disabled = false;
  } catch (err) {
    el('assign-device-error').textContent = err.message;
    el('assign-device-error').style.display = 'block';
  }
}
el('open-authorize-device').onclick = () => openAssignDeviceDialog(null);
el('assign-device-cancel').onclick = () => el('assign-device-dialog').close();
el('assign-device-form').onsubmit = async event => {
  event.preventDefault();
  const device_id = el('assign-device-id-input').value.trim();
  const license_id = el('assign-device-license-select').value;
  if (!device_id || !license_id) {
    el('assign-device-error').textContent = 'Device ID and customer license are required.';
    el('assign-device-error').style.display = 'block';
    return;
  }
  el('assign-device-submit').disabled = true;
  try {
    const result = await api('/devices/authorize', {
      device_id,
      license_id,
      reason: el('assign-device-reason').value.trim() || 'Authorized customer workstation',
    });
    el('assign-device-dialog').close();
    await refresh();
    el('result').textContent = result.message || 'Workstation authorized.';
  } catch (error) {
    el('assign-device-error').textContent = error.message;
    el('assign-device-error').style.display = 'block';
  } finally {
    el('assign-device-submit').disabled = false;
  }
};

// Regenerate Key
function openRegenerateKeyDialog(license) {
  pendingRegenerateKey = license;
  el('regenerate-key-license-id').textContent = license.license_id;
  el('regenerate-key-customer-name').textContent = license.customer || 'Unknown';
  el('regenerate-key-reason').value = '';
  el('regenerate-key-confirm').checked = false;
  el('regenerate-key-error').style.display = 'none';
  el('regenerate-key-dialog').showModal();
  el('regenerate-key-reason').focus();
}
el('regenerate-key-cancel').onclick = () => el('regenerate-key-dialog').close();
el('regenerate-key-form').onsubmit = async event => {
  event.preventDefault();
  if (!pendingRegenerateKey) return;
  el('regenerate-key-submit').disabled = true;
  try {
    const result = await api(`/licenses/${encodeURIComponent(pendingRegenerateKey.license_id)}/regenerate-key`, {
      confirm: true,
      confirmed_license_id: pendingRegenerateKey.license_id,
      reason: el('regenerate-key-reason').value.trim(),
    });
    el('regenerate-key-dialog').close();
    el('generated-key-input').value = result.activation_key;
    el('issued-customer').textContent = pendingRegenerateKey.customer;
    el('issued-license-id').textContent = pendingRegenerateKey.license_id;
    el('issued-expires').textContent = stamp(pendingRegenerateKey.expires_at);
    el('issued-devices').textContent = `${pendingRegenerateKey.max_devices} workstation${pendingRegenerateKey.max_devices > 1 ? 's' : ''}`;
    el('copy-btn-text').textContent = 'Copy Key';
    el('copy-feedback').textContent = '';
    el('success-key-dialog').showModal();
    await refresh();
  } catch (error) {
    el('regenerate-key-error').textContent = error.message;
    el('regenerate-key-error').style.display = 'block';
  } finally {
    el('regenerate-key-submit').disabled = false;
  }
};

// =========================================================================
// TOOLBAR CONTROLS, POLLING, SIGN OUT & INIT
// =========================================================================
el('refresh').onclick = () => {
  retryCount = 0;
  refresh();
};

let searchTimer = null;
for (const id of ['license-search', 'device-search', 'audit-search']) {
  el(id)?.addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      if (id === 'license-search') licenseOffset = 0;
      else if (id === 'device-search') {
        deviceOffset = 0;
        mobileOffset = 0;
      }
      refresh();
    }, 260);
  });
}

for (const id of ['license-status', 'device-type', 'device-status', 'mobile-location', 'audit-category', 'audit-hide-views']) {
  el(id)?.addEventListener('change', () => {
    if (id === 'license-status') licenseOffset = 0;
    else if (id === 'device-type' || id === 'device-status' || id === 'mobile-location') {
      deviceOffset = 0;
      mobileOffset = 0;
      updateDeviceFilterVisibility();
    }
    refresh();
  });
}

el('licenses-previous').onclick = () => { licenseOffset = Math.max(0, licenseOffset - PAGE_SIZE); refresh(); };
el('licenses-next').onclick = () => { licenseOffset += PAGE_SIZE; refresh(); };
el('previous').onclick = () => {
  if (el('device-type').value === 'mobile') mobileOffset = Math.max(0, mobileOffset - PAGE_SIZE);
  else deviceOffset = Math.max(0, deviceOffset - PAGE_SIZE);
  refresh();
};
el('next').onclick = () => {
  if (el('device-type').value === 'mobile') mobileOffset += PAGE_SIZE;
  else deviceOffset += PAGE_SIZE;
  refresh();
};

el('logout').onclick = async () => {
  el('logout').disabled = true;
  try {
    await api('/logout', {});
    location.assign('/admin/sign-in');
  } catch (error) {
    el('error').textContent = error.message;
    el('logout').disabled = false;
  }
};

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    if (pollTimer) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  } else {
    const elapsed = lastSync ? Date.now() - lastSync.getTime() : Infinity;
    if (elapsed >= POLL_INTERVAL) refresh();
    else scheduleNextPoll(POLL_INTERVAL - elapsed);
  }
});

window.addEventListener('hashchange', () => {
  const parsed = parseHash();
  if (parsed.kind === 'inspect_license') {
    openInspectLicense(parsed.licenseId, parsed.tab, {
      deviceId: parsed.focus,
      mobileId: parsed.focus,
    });
  } else if (parsed.kind === 'inspect_device') {
    openInspectFromDesktop({ device_id: parsed.deviceId, license_id: null });
  } else {
    if (inspectState.open) closeInspectDrawer(true);
    switchView(parsed.view, { keepHash: true });
  }
});

// Boot
updateDeviceFilterVisibility();
const initialRoute = parseHash();
if (initialRoute.kind === 'view') {
  switchView(initialRoute.view, { keepHash: true });
} else {
  switchView('licenses', { keepHash: true });
  if (initialRoute.kind === 'inspect_license') {
    openInspectLicense(initialRoute.licenseId, initialRoute.tab, {
      deviceId: initialRoute.focus,
      mobileId: initialRoute.focus,
    });
  } else if (initialRoute.kind === 'inspect_device') {
    openInspectFromDesktop({ device_id: initialRoute.deviceId, license_id: null });
  }
}
refresh();
