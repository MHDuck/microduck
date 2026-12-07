'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// Exercise the shipped restart handler with deferred JSON-RPC replies; no device connection.
const source = fs.readFileSync(path.join(__dirname, '../app.js'), 'utf8');
const start = source.indexOf('  async function restartRobot() {');
const end = source.indexOf('  async function switchDriveMode(mode) {', start);
assert.ok(start >= 0 && end > start, 'restart handler must be present');

function fixture(overrides = {}) {
  let resolve, reject;
  const result = new Promise((yes, no) => { resolve = yes; reject = no; });
  const calls = [], effects = [], messages = [];
  const context = {
    state: { online: false, foreground: true, host: '192.168.1.2', networkBinding: { host: '192.168.1.2', generation: 4 },
      loginEpoch: null, powerBusy: false, connecting: false, wifiBusy: false, ...overrides },
    sessionEpoch: 9, updater: null, reconnectTimer: null, clearTimeout() {},
    cancelWebReconnect: () => effects.push('cancel-reconnect'),
    resetPads: () => effects.push('reset-pads'),
    webBackend: { close: () => effects.push('cancel-backend') },
    servos: { disconnect: () => effects.push('cancel-servos') },
    validHost: value => value === '192.168.1.2',
    manual: { suspend: () => effects.push('suspend') },
    cancelStandUp: message => effects.push('cancel-standup'),
    disconnectLan: (release, diagnostics) => {
      effects.push(['disconnect', release, diagnostics]);
      context.sessionEpoch++; context.state.online = false; context.channelOpen = false;
    },
    beginWebReconnect: () => {
      assert.equal(context.state.powerBusy, false, 'Reconnect must be scheduled after the restart guard is released');
      context.disconnectLan(false, true);
      effects.push('reconnect');
    },
    standUpMessage: (message, failed) => messages.push({ message, failed: Boolean(failed) }),
    channelOpen: true,
    rtc: {
      isOpen: () => context.channelOpen,
      rpc: (method, params, timeout) => {
        assert.equal(context.channelOpen, true, 'The transport must stay open for its own reply');
        calls.push({ method, params: JSON.parse(JSON.stringify(params)), timeout });
        return result;
      },
    },
    native: () => { throw new Error('Restart cannot use native HTTP or BLE'); },
    explain: error => error.message,
    renderEnabled() {}, renderConnection() {}, renderStatus() {},
  };
  vm.runInNewContext(source.slice(start, end) + ';globalThis.run = restartRobot;', context);
  return { context, calls, effects, messages, resolve, reject };
}

test('initialization can recover offline control and unhealthy hardware using one JSON-RPC request on the open WebRTC channel', async () => {
  for (const online of [false, true]) for (const mode of ['web', 'service']) {
    const f = fixture({ online, mode, status: { health: { healthy: false, imu: { ready: false } } } });
    const pending = f.context.run();
    await f.context.run();
    assert.equal(f.context.state.powerBusy, true);
    assert.deepEqual(f.calls, [{ method: 'system.restartRobot', params: {}, timeout: 10000 }]);
    assert.equal(f.effects.some(effect => Array.isArray(effect) && effect[0] === 'disconnect'), false, 'Do not close RTC before its acknowledgement');
    assert.equal(f.context.channelOpen, true);
    f.resolve({ accepted: true }); await pending;
    assert.equal(f.context.state.powerBusy, false);
    assert.equal(f.context.state.online, false);
    assert.deepEqual(f.effects.slice(-2), [['disconnect', false, true], 'reconnect']);
    assert.match(f.messages.at(-1).message, /重启请求已提交/);
    assert.match(f.messages.at(-1).message, /自动重连/);
    assert.equal(f.calls.length, 1);
  }
});

test('failure, timeout and refusal reconnect the channel without replaying restart or stand-up', async () => {
  for (const reply of [{ accepted: false, reason: 'systemd refused' }, {}, null, new Error('请求超时'), Object.assign(new Error('method not found'), {code:-32601})]) {
    const f = fixture();
    const pending = f.context.run();
    if (reply instanceof Error) f.reject(reply); else f.resolve(reply);
    await pending;
    assert.equal(f.context.state.powerBusy, false);
    assert.equal(f.messages.at(-1).failed, true);
    assert.match(f.messages.at(-1).message, /重启未确认.*不会自动重发/);
    if (reply?.code === -32601) assert.match(f.messages.at(-1).message, /更新 mediad、configd/);
    assert.deepEqual(f.effects.slice(-2), [['disconnect', false, true], 'reconnect']);
    assert.equal(f.calls.length, 1);
  }
});

test('late success or failure for the old connection cannot replace a new device status', async () => {
  for (const fail of [false, true]) {
    const f = fixture();
    const pending = f.context.run();
    f.context.sessionEpoch++;
    f.messages.push({ message: 'new-device', failed: false });
    if (fail) f.reject(new Error('old request failed')); else f.resolve({ accepted: true });
    await pending;
    assert.deepEqual(f.messages.at(-1), { message: 'new-device', failed: false });
    assert.equal(f.effects.some(effect => Array.isArray(effect) && effect[0] === 'disconnect'), false, 'A late reply must not close a newer session');
    assert.equal(f.effects.includes('reconnect'), false, 'A late reply must not reconnect the old device');
    assert.equal(f.calls.length, 1);
  }
});

test('background, closed WebRTC, changing connection and OTA never submit a restart', async () => {
  for (const blocked of [{ foreground: false }, { channelClosed: true }, { loginEpoch: 10 }, { connecting: true }, { wifiBusy: true }, { updating: true }]) {
    const f = fixture(blocked);
    if (blocked.updating) f.context.updater = { applying: true };
    if (blocked.channelClosed) f.context.channelOpen = false;
    await assert.rejects(f.context.run(), /前台|升级/);
    assert.deepEqual(f.calls, []);
    assert.deepEqual(f.effects, []);
  }
});
