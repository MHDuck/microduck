'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// Execute the shipped retry functions with a fake clock and transports. No robot is contacted.
const source = fs.readFileSync(path.join(__dirname, '../app.js'), 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));
function fragment(from, to) {
  const start = source.indexOf(from), end = source.indexOf(to, start);
  assert.ok(start >= 0 && end > start, `Missing production fragment: ${from}`);
  return source.slice(start, end);
}
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function fixture(mode = 'web') {
  const timers = new Map(), calls = [], notices = [], effects = [], nodes = new Map();
  let timerId = 0;
  const context = {
    state: { online: true, mode, foreground: true, powerBusy: false, host: '192.168.1.2',
      camera: false, signallingPort: 8443, connectionPin: mode === 'service' ? '123456' : '', loginEpoch: null, statusPending: null,
      connecting: false, scanning: false, wifiBusy: false, settings: { connectionMode: mode } },
    sessionEpoch: 1, webReconnect: null, reconnectTimer: null, updater: null,
    document: { hidden: false },
    setTimeout: (callback, delay) => { timers.set(++timerId, { callback, delay }); return timerId; },
    clearTimeout: id => timers.delete(id),
    $: id => {
      if (!nodes.has(id)) nodes.set(id, { open: false, showModal() { this.open = true; } });
      return nodes.get(id);
    },
    validHost: host => /^192\.168\.1\.\d+$/.test(host),
    networkFailure: (error, phase, host) => notices.push({ error: error.message, phase, host }),
    renderNetwork() {}, renderConnection() {}, renderEnabled() {}, renderStatus() {},
    resetPads: () => effects.push('reset'), manual: { suspend: () => effects.push('suspend') },
    cancelStandUp() {}, cameraState() {}, diagnostics: { stop() {} },
    webBackend: { cancelMouth() {} }, servos: { release: async () => {}, disconnect() {} },
    disconnectLan: () => {
      effects.push('disconnect'); context.sessionEpoch++;
      context.state.online = false; context.state.camera = false; context.state.loginEpoch = null;
    },
    closeRtc: () => effects.push('close-rtc'),
    login: async (host, pin, selectedMode, task) => {
      calls.push({ host, pin, mode: selectedMode, task });
      throw new Error('robotd is still restarting');
    },
    rtc: {
      connect: (host, port) => calls.push({ rtc: true, host, port }),
      waitOpen: async () => { throw new Error('RTC still unavailable'); },
      isOpen: () => false,
      close: () => effects.push('close-rtc'),
    },
    setCamera: value => effects.push(['preview', value]),
    toast: message => effects.push(['toast', message]),
    explain: error => error.message,
    empty() {}, native: async op => { calls.push({ native: op }); return {}; },
  };
  vm.runInNewContext(fragment('  function cancelWebReconnect(', '  async function readPhoneNetwork(')
    + ';globalThis.begin = beginWebReconnect;globalThis.cancel = cancelWebReconnect;', context);
  async function tick() {
    assert.equal(timers.size, 1, 'Only one retry timer may be scheduled');
    const [id, { callback, delay }] = timers.entries().next().value;
    assert.equal(delay, 2000, 'Each retry waits exactly two seconds');
    timers.delete(id);
    await callback();
    await flush();
  }
  return { context, timers, calls, notices, effects, nodes, tick };
}

test('web and service control recovery retry the same host every two seconds exactly ten times', async () => {
  for (const mode of ['web', 'service']) {
    const f = fixture(mode);
    f.context.begin(new Error('connection lost'));
    assert.equal(f.context.state.online, false);
    assert.equal(f.calls.length, 0, 'The first attempt must wait two seconds too');
    for (let attempt = 1; attempt <= 10; attempt++) {
      await f.tick();
      assert.equal(f.calls.length, attempt);
      assert.equal(f.calls.at(-1).host, '192.168.1.2');
      assert.equal(f.calls.at(-1).mode, mode);
      assert.equal(f.calls.at(-1).pin, mode === 'service' ? '123456' : '');
      assert.ok(f.calls.at(-1).task, 'The login must carry retry ownership across awaits');
    }
    assert.equal(f.timers.size, 0);
    assert.equal(f.context.webReconnect, null);
    assert.match(f.notices.at(-1).error, /10|十/);
    assert.equal(f.calls.some(call => call.native), false, 'Retry must not scan BLE');
  }
});

test('repeated disconnect notifications do not reset the retry count or start parallel attempts', async () => {
  const f = fixture();
  f.context.begin(new Error('first disconnect'));
  const task = f.context.webReconnect;
  for (let attempt = 1; attempt <= 10; attempt++) {
    f.context.begin(new Error('duplicate disconnect'));
    assert.equal(f.context.webReconnect, task);
    await f.tick();
  }
  assert.equal(f.calls.length, 10);
  assert.equal(f.timers.size, 0);
});

test('a successful retry stops the loop and can restore preview without replaying controls', async () => {
  const f = fixture();
  f.context.state.camera = true;
  f.context.login = async (host, pin, mode, task) => { f.calls.push({ host, pin, mode, task }); };
  f.context.begin(new Error('connection lost'));
  await f.tick();
  assert.equal(f.calls.length, 1);
  assert.equal(f.timers.size, 0);
  assert.equal(f.context.webReconnect, null);
  assert.deepEqual(f.effects.filter(value => Array.isArray(value) && value[0] === 'preview'), [['preview', true]]);
  assert.equal(f.effects.filter(value => Array.isArray(value) && value[0] === 'toast').length, 1);
});

test('background time pauses retries without spending attempts', async () => {
  for (const hidden of [true, false]) {
    const f = fixture();
    f.context.begin(new Error('connection lost'));
    f.context.document.hidden = hidden;
    f.context.state.foreground = hidden;
    for (let i = 0; i < 3; i++) await f.tick();
    assert.equal(f.calls.length, 0);
    assert.equal(f.context.webReconnect.attempts, 0);
    f.context.document.hidden = false; f.context.state.foreground = true;
    await f.tick();
    assert.equal(f.calls.length, 1);
  }
});

test('manual cancellation stops both queued and in-flight retry completion', async () => {
  for (const inFlight of [false, true]) for (const success of [false, true]) {
    const f = fixture(), result = deferred();
    f.context.login = async () => result.promise;
    f.context.begin(new Error('connection lost'));
    const pending = inFlight ? f.tick() : null;
    if (inFlight) await flush();
    f.context.cancel();
    const epoch = f.context.sessionEpoch;
    f.context.state.host = '192.168.1.9';
    if (inFlight) {
      if (success) result.resolve(); else result.reject(new Error('late old failure'));
      await pending;
    }
    assert.equal(f.timers.size, 0);
    assert.equal(f.context.webReconnect, null);
    assert.equal(f.context.state.host, '192.168.1.9');
    assert.equal(f.context.sessionEpoch, epoch);
    assert.equal(f.effects.some(value => Array.isArray(value) && ['toast', 'preview'].includes(value[0])), false);
  }
});

test('connection entry buttons and scanning immediately cancel a pending automatic retry', async () => {
  for (const id of ['openDevices', 'bannerConnect', 'scanDevices']) {
    const f = fixture();
    vm.runInNewContext(fragment('  async function scan() {', '  function finishScan(')
      + fragment('  function openDevices()', "  $('showLan').onclick"), f.context);
    f.context.begin(new Error('connection lost'));
    await f.context.$(id).onclick();
    assert.equal(f.context.webReconnect, null, id);
    assert.equal(f.timers.size, 0, id);
    assert.equal(f.calls.filter(call => !call.native).length, 0);
  }
});

test('service-only RTC recovery keeps the HTTP session and has the same retry limit', async () => {
  const f = fixture('service');
  f.context.begin(new Error('RTC lost'), true);
  assert.equal(f.context.state.online, true);
  for (let attempt = 1; attempt <= 10; attempt++) await f.tick();
  assert.equal(f.calls.length, 10);
  assert.ok(f.calls.every(call => call.rtc && call.host === '192.168.1.2' && call.port === 8443));
  assert.equal(f.effects.includes('disconnect'), false);
  assert.equal(f.timers.size, 0);
  assert.equal(f.context.webReconnect, null);
});

test('cancelling at any login await prevents the old retry from overwriting a new connection', async () => {
  for (const stage of ['release', 'login', 'rtc', 'initialize', 'identity', 'status', 'settings', 'models']) {
    const f = fixture(), gate = deferred(), visited = [], released = [];
    const context = f.context;
    function wait(at, value) {
      visited.push(at);
      return stage === at ? gate.promise.then(() => value) : Promise.resolve(value);
    }
    context.servos.release = () => wait('release');
    context.diagnostics = { stop() {}, start() {}, poll() {} };
    context.rtc.waitOpen = () => wait('rtc');
    context.native = (op, args) => {
      if (op === 'login') return wait('login', { host: '192.168.1.2', mode: 'web', networkGeneration: 42 });
      if (op === 'setIdentity') return wait('identity', {});
      if (op === 'loadSettings') return wait('settings', {});
      throw new Error(`Unexpected operation ${op}`);
    };
    context.window = { DuckWebBackend: class {
      initialize() { return wait('initialize', { serial: 'old-duck' }); }
      close() {}
    } };
    context.refreshStatus = () => wait('status');
    context.refreshModels = () => wait('models');
    context.refreshAudio = context.refreshDetection = async () => {};
    context.C = { settings: value => value };
    context.renderJoystickSpeed = context.renderLayout = context.renderActions = () => {};
    context.persistSettings = () => f.effects.push('save-settings');
    context.releaseNativeNetwork = async binding => released.push(binding);
    vm.runInNewContext(fragment('  async function login(', '  async function scan() {'), context);
    context.begin(new Error('connection lost'));
    const attempt = f.tick();
    await flush();
    assert.ok(visited.includes(stage), `The test must reach ${stage} before cancelling`);
    context.cancel();
    const newBinding = { host: '192.168.1.9', generation: 99 }, newBackend = { marker: 'new-duck' };
    context.sessionEpoch++;
    context.state.host = newBinding.host; context.state.online = true;
    context.state.loginEpoch = context.sessionEpoch;
    context.state.networkBinding = newBinding; context.webBackend = newBackend;
    const newEpoch = context.sessionEpoch, noticeCount = f.notices.length;
    gate.resolve(); await attempt;
    assert.equal(context.state.host, newBinding.host, stage);
    assert.equal(context.state.online, true, stage);
    assert.equal(context.webBackend, newBackend, stage);
    assert.equal(context.state.networkBinding, newBinding, stage);
    assert.equal(context.sessionEpoch, newEpoch, stage);
    assert.equal(context.state.loginEpoch, newEpoch, stage);
    assert.equal(f.notices.length, noticeCount, 'Old failures cannot replace current connection diagnostics');
    assert.equal(f.timers.size, 0, stage);
    assert.equal(f.effects.includes('save-settings'), false, stage);
    assert.ok(released.every(binding => binding !== newBinding), 'Only the old network lease may be released');
  }
});

test('duplicate native network-loss events share the same pending retry budget', async () => {
  const f = fixture();
  f.context.window = {};
  f.context.readPhoneNetwork = async () => {};
  vm.runInNewContext(fragment('  window.duckNativeEvent =', '  async function request('), f.context);
  f.context.window.duckNativeEvent({ type: 'networkLost', reason: 'wifi disconnected' });
  const task = f.context.webReconnect;
  assert.ok(task);
  for (let attempt = 1; attempt <= 9; attempt++) {
    await f.tick();
    f.context.window.duckNativeEvent({ type: 'networkLost', reason: 'wifi still disconnected' });
    assert.equal(f.context.webReconnect, task);
    assert.equal(task.attempts, attempt);
  }
  await f.tick();
  assert.equal(f.calls.length, 10);
  assert.equal(f.timers.size, 0);
});

test('losing the network after nine service RTC retries leaves only one full connection attempt', async () => {
  const f = fixture('service');
  f.context.window = {};
  f.context.readPhoneNetwork = async () => {};
  vm.runInNewContext(fragment('  window.duckNativeEvent =', '  async function request('), f.context);
  f.context.begin(new Error('RTC disconnected'), true);
  for (let attempt = 1; attempt <= 9; attempt++) await f.tick();
  assert.ok(f.calls.every(call => call.rtc));
  f.context.window.duckNativeEvent({ type: 'networkLost', reason: 'wifi disconnected too' });
  assert.equal(f.context.webReconnect.rtcOnly, false);
  assert.equal(f.context.webReconnect.attempts, 9, 'Changing recovery scope cannot reset the outage budget');
  assert.equal(f.context.state.online, false);
  await f.tick();
  assert.equal(f.calls.length, 10);
  assert.equal(f.calls.at(-1).mode, 'service');
  assert.equal(f.calls.at(-1).host, '192.168.1.2');
  assert.equal(f.context.webReconnect, null);
  assert.equal(f.timers.size, 0);
});

test('a cancelled service RTC waiter cannot reconnect or restore servo reads when it later settles', async () => {
  for (const cancelled of [false, true]) for (const success of [false, true]) {
    const f = fixture('service'), ready = deferred();
    const context = f.context;
    let servoConnects = 0;
    context.state.online = false;
    context.isPin = pin => /^\d{6}$/.test(pin);
    context.diagnostics = { stop() {}, start() {}, poll() {} };
    context.native = async op => {
      if (op === 'login') return { host: '192.168.1.2', mode: 'service', networkGeneration: 42 };
      if (op === 'loadSettings') return {};
      throw new Error(`Unexpected operation ${op}`);
    };
    context.rtc.epoch = 1;
    context.rtc.connect = () => context.rtc.epoch++;
    context.rtc.close = () => context.rtc.epoch++;
    context.rtc.waitOpen = () => ready.promise;
    context.servos.connect = () => servoConnects++;
    context.refreshStatus = context.refreshModels = context.refreshAudio = context.refreshDetection = async () => {};
    context.C = { settings: value => value };
    context.renderJoystickSpeed = context.renderLayout = context.renderActions = context.persistSettings = () => {};
    vm.runInNewContext(fragment('  async function login(', '  async function scan() {'), context);
    await context.login('192.168.1.2', '123456', 'service');
    const epoch = context.sessionEpoch;
    assert.equal(context.state.online, true, 'Service HTTP can finish login before RTC is ready');
    if (cancelled) {
      context.begin(new Error('RTC disconnected before opening'), true);
      context.cancel();
      assert.equal(context.sessionEpoch, epoch, 'RTC-only cancellation leaves the HTTP session unchanged');
    }
    if (success) ready.resolve(); else ready.reject(new Error('old RTC closed'));
    await flush();
    assert.equal(servoConnects, !cancelled && success ? 1 : 0);
    assert.equal(Boolean(context.webReconnect), !cancelled && !success);
    assert.equal(f.timers.size, !cancelled && !success ? 1 : 0);
  }
});
