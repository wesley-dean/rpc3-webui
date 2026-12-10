'use strict';
const byId = id => document.getElementById(id);
let config;
const panels = new Map();
function node(tag, text, cls) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}
async function api(path, options = {}) {
  const response = await fetch(path, {cache: 'no-store', credentials: 'same-origin', ...options});
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${response.status}`);
  return data;
}
function base(id) { return `/api/devices/${encodeURIComponent(id)}`; }
function setBusy(panel, busy) {
  panel.busy = busy;
  panel.refresh.disabled = busy;
  for (const button of panel.table.querySelectorAll('button')) button.disabled = busy;
}
function draw(panel, outlets) {
  panel.table.replaceChildren();
  for (const outlet of outlets) {
    const row = node('div', undefined, 'outlet');
    const name = node('div');
    name.append(node('span', `OUTLET ${outlet.number}`, 'eyebrow'), node('strong', outlet.name));
    const state = outlet.on === true ? 'On' : outlet.on === false ? 'Off' : 'Unknown';
    row.append(name, node('span', state, `state ${state.toLowerCase()}`));
    const controls = node('div', undefined, 'controls');
    if (outlet.protected) controls.append(node('span', 'Protected', 'muted'));
    else if (config.control_enabled && typeof outlet.on === 'boolean') {
      const actions = outlet.on ? ['off', 'reboot'] : ['on'];
      for (const action of actions) {
        const button = node('button', action === 'reboot' ? 'Reboot' : action === 'on' ? 'Turn on' : 'Turn off');
        if (action !== 'on') button.className = 'disruptive';
        button.addEventListener('click', () => operate(panel, outlet, action));
        controls.append(button);
      }
    } else controls.append(node('span', '—', 'muted'));
    row.append(controls); panel.table.append(row);
  }
}
async function refresh(panel, message = '') {
  if (panel.busy) return;
  setBusy(panel, true);
  panel.table.replaceChildren();
  panel.status.textContent = 'Reading device…';
  try {
    const result = await api(`${base(panel.id)}/status`);
    draw(panel, result.outlets);
    panel.status.textContent = `${message ? message + ' ' : ''}Read at ${new Date().toLocaleTimeString()}`;
  } catch (error) { panel.status.textContent = `${message ? message + ' ' : ''}${error.message}`; }
  finally { setBusy(panel, false); }
}
async function operate(panel, outlet, action) {
  if (panel.busy || !window.confirm(`${action.toUpperCase()} ${panel.name} / outlet ${outlet.number} (${outlet.name})?`)) return;
  setBusy(panel, true);
  panel.status.textContent = 'Checking state and sending command…';
  let message;
  try {
    const result = await api(`${base(panel.id)}/outlets/${outlet.number}`, {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': config.csrf_token},
      body: JSON.stringify({action, expected_on: outlet.on, confirmed: true})
    });
    message = result.message;
  } catch (error) { message = error.message; }
  // Always discard previous status; no automatic repeat of a power command.
  setBusy(panel, false);
  await refresh(panel, message);
}
async function init() {
  try {
    config = await api('/api/devices');
    byId('mode').textContent = config.control_enabled ? 'Power control enabled · commands require confirmation' : 'Read-only mode · power controls disabled';
    for (const device of config.devices) {
      const section = node('section');
      const header = node('div', undefined, 'device-header');
      const title = node('h2', device.name);
      const button = node('button', 'Refresh');
      header.append(title, button);
      const status = node('p', 'Not yet read', 'status'); status.setAttribute('role', 'status');
      const table = node('div');
      section.append(header, status, table); byId('devices').append(section);
      const panel = {id: device.id, name: device.name, refresh: button, status, table, busy: false};
      panels.set(device.id, panel);
      button.addEventListener('click', () => refresh(panel));
    }
    byId('refresh').disabled = false;
    byId('refresh').addEventListener('click', () => Promise.all([...panels.values()].map(p => refresh(p))));
    await Promise.all([...panels.values()].map(p => refresh(p)));
  } catch (error) { byId('global').textContent = error.message; }
}
init();
