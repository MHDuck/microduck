'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// Run the shipped functions with deferred fake replies; never open a device connection.
const source = fs.readFileSync(path.join(__dirname, '../app.js'), 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function fragment(from, to) {
  const start = source.indexOf(from), end = source.indexOf(to, start);
  assert.ok(start >= 0 && end > start, 'production lifecycle function must be present');
  return source.slice(start, end);
}

test('model refresh cannot overlap a file operation or release a newer session', async () => {
  const state = { online: true }, calls = [];
  const context = { state, sessionEpoch: 1, renderEnabled() {}, renderModels() {}, renderActions() {}, renderStatus() {},
    request: async () => { calls.push('list'); return { items: [] }; } };
  vm.runInNewContext(fragment('  function modelLibraryBusy()', '  async function applyModel(model) {'), context);
  const first = deferred(), second = deferred();
  const upload = context.libraryOperation(() => first.promise);
  await context.refreshModels();
  await context.libraryOperation(async () => calls.push('delete'));
  assert.deepEqual(calls, []);
  context.sessionEpoch++;
  const next = context.libraryOperation(() => second.promise);
  first.resolve();
  await upload;
  assert.equal(context.modelLibraryBusy(), true);
  second.resolve();
  await next;
  await context.refreshModels();
  assert.deepEqual(calls, ['list']);
  assert.equal(context.modelLibraryBusy(), false);
});

function modeFixture() {
  const elements = new Map(), calls = [], gate = deferred();
  const context = {
    state: { online: true, foreground: true, loginEpoch: null, driveModeTask: null,
      status: { mode: { mode: 'walk' }, voice: { enabled: false }, telemetry_stale: false } },
    sessionEpoch: 1, standUpTask: null, servos: { locked: false }, updater: null,
    manual: { suspend() {}, pending: null, releasing: false }, resetPads() {}, renderEnabled() {}, renderActions() {}, drawPads() {},
    $: id => { if (!elements.has(id)) elements.set(id, { textContent: '' }); return elements.get(id); },
    post: async (path, body) => { calls.push({ path, ...body }); return { mode_switch: { accepted: true } }; },
    refreshStatus: () => gate.promise, explain: error => error.message, Date, setTimeout
  };
  vm.runInNewContext(fragment('  async function switchDriveMode(mode) {', "  for (const [id, mode] of [['driveWalk'")
    + ';globalThis.switchMode = switchDriveMode;', context);
  return { context, calls, gate, elements };
}

test('APP waits for confirmed mode and reports model load failures without claiming success', async () => {
  for (const outcome of ['success', 'failure', 'disconnect']) {
    const f = modeFixture(), switching = f.context.switchMode('roller');
    await flush();
    assert.match(f.elements.get('driveModeStatus').textContent, /等待模型加载/);
    assert.equal(f.context.state.status.mode.mode, 'walk');
    assert.deepEqual(f.calls, [{ path: '/api/control', kind: 'mode', mode: 'roller' }]);
    if (outcome === 'success') f.context.state.status.mode.mode = 'roller';
    if (outcome === 'failure') f.context.state.status.error = 'rollerswalk model missing';
    if (outcome === 'disconnect') f.context.sessionEpoch++;
    const rejected = outcome === 'failure' ? assert.rejects(switching, /model missing/) : null;
    f.gate.resolve();
    if (rejected) await rejected; else await switching;
    assert.equal(f.context.state.driveModeTask, null);
    assert.match(f.elements.get('driveModeStatus').textContent,
      outcome === 'success' ? /已切换为轮滑/ : outcome === 'failure' ? /切换未确认.*model missing/ : /等待已取消/);
  }
});

test('APP cancels mode submission if device changes while an old manual request drains', async () => {
  const f = modeFixture();
  f.context.manual.pending = f.gate.promise;
  const switching = f.context.switchMode('roller');
  f.context.sessionEpoch++;
  f.gate.resolve(); await switching;
  assert.deepEqual(f.calls, []);
  assert.equal(f.context.state.driveModeTask, null);
});

test('same-mode reload waits while switching, ignoring a previous model failure until completion', async () => {
  for (const staleError of [null, 'previous roller model failure']) {
    const f = modeFixture();
    let polls = 0, completed = false;
    f.context.setTimeout = resolve => { setImmediate(resolve); };
    f.context.refreshStatus = async () => {
      polls++;
      f.context.state.status = { ...f.context.state.status,
        mode: { mode: 'walk', switching: polls === 1 },
        error: polls === 1 ? staleError : null,
        models: { unavailable: polls === 1 ? staleError : null },
        health: { healthy: polls > 1, reason: polls === 1 ? staleError : null } };
      assert.equal(completed, false);
    };
    await f.context.switchMode('walk'); completed = true;
    assert.equal(polls, 2, 'neither target equality nor old errors may finish a pending reload');
    assert.match(f.elements.get('driveModeStatus').textContent, /已切换为行走/);
  }
});

test('same-mode button allows retry on unavailable model but stays disabled during a switch', () => {
  for (const [unavailable, switching, disabled] of [[null, false, true], ['model failed', false, false], ['model failed', true, true]]) {
    const elements = new Map();
    const context = { state: { online: true, foreground: true, loginEpoch: null,
      status: { mode: { mode: 'walk', switching }, models: { unavailable }, voice: { enabled: false } } },
      updating: false, standUpTask: null, servos: { locked: false },
      $: id => { if (!elements.has(id)) elements.set(id, { setAttribute() {} }); return elements.get(id); } };
    vm.runInNewContext(fragment('    const driveMode = state.status?.mode?.mode;', '    renderPhoneSpeech();'), context);
    assert.equal(elements.get('driveWalk').disabled, disabled);
  }
});

test('system file picker waits for native completion or cancellation without a late hidden replacement after JS timeout', async () => {
  const timers = new Map(), calls = [];
  let timerId = 0;
  const context = {
    window: { DuckNative: { send: text => calls.push(JSON.parse(text)) } }, nextId: 1, pending: new Map(),
    setTimeout: task => { timers.set(++timerId, task); return timerId; }, clearTimeout: id => timers.delete(id)
  };
  vm.runInNewContext(fragment('  function native(', '  window.duckNativeEvent =') + ';globalThis.sendNative = native;', context);
  let completed = false;
  const selecting = context.sendNative('pickUpload', { kind: 'audio', tag: 'greet' });
  selecting.then(() => { completed = true; });
  const network = context.sendNative('request', { method: 'GET', path: '/api/audio' });
  const rejected = assert.rejects(network, /请求超时/);
  for (const task of [...timers.values()]) task();
  await rejected; await flush();
  assert.equal(completed, false);
  assert.equal(context.pending.size, 1);
  context.window.duckNativeResult({ id: calls[0].id, result: { item: { name: 'new.wav' } } });
  assert.equal((await selecting).item.name, 'new.wav');
  assert.equal(context.pending.size, 0);
  const cancelled = context.sendNative('pickUpload', { kind: 'audio' });
  const cancelResult = assert.rejects(cancelled, /取消选择/);
  context.window.duckNativeResult({ id: calls[2].id, error: '已取消选择文件' });
  await cancelResult;
  assert.equal(context.pending.size, 0);
});

function commandFixture(waitFor) {
  const gate = deferred(), calls = [], token = { epoch: 1 };
  let releases = 0;
  const context = {
    state: { online: true, foreground: true, powerBusy: false, loginEpoch: null, host: 'old-duck' },
    sessionEpoch: 1, phoneCommandTask: token, updater: null, document: { querySelector: () => null },
    centered: () => true, availableButton() {}, resetPads() {}, cancelStandUp() {}, setTimeout,
    manual: { pending: waitFor === 'drain' ? gate.promise : null, releasing: false },
    servos: { release: () => { releases++; return waitFor === 'servo' ? gate.promise : Promise.resolve(); } },
    post: async (route, body, owner) => {
      assert.equal(owner, token);
      calls.push({ target: context.state.host, route, kind: body.kind }); return {};
    },
    acceptControl() {}, refreshStatus: async () => {}
  };
  const functions = fragment('  function assertPhoneCommand(task) {', '  function availableButton(')
    + fragment('  async function drainPhoneMotion(token) {', '  async function startPhoneMove(')
    + fragment('  async function executePhoneCommand(command, token) {', '  async function beginPhoneSpeech(');
  vm.runInNewContext(functions + ';globalThis.execute = executePhoneCommand;', context);
  return { gate, calls, token, context, releases: () => releases };
}

test('voice stop/relax/init awaiting servo release or motion drain cannot cross a device, lifecycle or command boundary', async () => {
  for (const waitFor of ['servo', 'drain']) for (const control of ['stop', 'relax', 'init'])
    for (const change of ['device', 'background', 'offline', 'replacement', 'manual', 'none']) {
      const f = commandFixture(waitFor), context = f.context;
      const action = context.execute({ kind: 'control', control, label: control }, f.token);
      const rejected = change === 'none' ? null : assert.rejects(action, /语音指令已取消/);
      await flush();
      if (change === 'device') { context.state.host = 'new-duck'; context.sessionEpoch++; }
      if (change === 'background') context.state.foreground = false;
      if (change === 'offline') context.state.online = false;
      if (change === 'replacement') context.phoneCommandTask = { epoch: 1 };
      if (change === 'manual') context.centered = () => false;
      f.gate.resolve();
      if (rejected) {
        await rejected; assert.deepEqual(f.calls, [], `${waitFor}/${control}/${change}`);
        if (waitFor === 'drain') assert.equal(f.releases(), 0, 'Invalidated task must not even release a newer servo session');
      } else {
        await action;
        assert.deepEqual(f.calls, [{ target: 'old-duck', route: '/api/control', kind: control }]);
      }
    }
});

test('a voice command waiting for an in-flight manual release stops when another command or joystick takes ownership', async () => {
  for (const change of ['replacement', 'manual']) {
    const f = commandFixture('none');
    f.context.manual.releasing = true;
    const action = f.context.execute({ kind: 'control', control: 'stop', label: '停止' }, f.token);
    const rejected = assert.rejects(action, /语音指令已取消/);
    if (change === 'replacement') f.context.phoneCommandTask = { epoch: 1 };
    else f.context.centered = () => false;
    await rejected;
    assert.deepEqual(f.calls, []); assert.equal(f.releases(), 0);
  }
});

test('an expired old voice timer cannot clear a newer movement or the joystick owner', () => {
  for (const replacement of [{ timer: 'new-timer' }, null]) {
    const old = { timer: 'old-timer' }, resets = [], cleared = [];
    const context = { phoneMotion: replacement, phoneSpeechTask: null,
      clearTimeout: timer => cleared.push(timer), manual: { reset: () => resets.push('reset') },
      drawPads: () => resets.push('draw'), $: () => ({ textContent: '' }) };
    vm.runInNewContext(fragment('  function stopPhoneMotion(message, task = phoneMotion) {', '  function cancelPhoneInput(')
      + ';globalThis.stop = stopPhoneMotion;', context);
    context.stop('old timer completed', old);
    assert.equal(context.phoneMotion, replacement);
    assert.deepEqual(resets, []); assert.deepEqual(cleared, []);
    if (replacement) {
      context.stop('new timer completed', replacement);
      assert.equal(context.phoneMotion, null);
      assert.deepEqual(cleared, ['new-timer']); assert.deepEqual(resets, ['reset', 'draw']);
    }
  }
});

test('Wi-Fi readings expire and an old session or failed service cannot replay a cached signal', () => {
  const nodes = { duckWifiSignal: {}, dialogDuckWifiSignal: {}, systemWifiSignal: {} };
  const network = { state: 'connected', rssi_dbm: -57, signal: 75 };
  const state = { network, online: true, mode: 'service', networkSource: '扩展服务',
    networkEpoch: 1, duckNetworkAt: 5000, status: { network } };
  const context = { state, C: require('../duck-core.js'), sessionEpoch: 1, $: id => nodes[id], Date: { now: () => 6000 } };
  vm.runInNewContext(fragment('  function renderWifiSignal()', '  function renderNetwork()'), context);
  function expectReading(reading) {
    context.renderWifiSignal();
    for (const node of Object.values(nodes)) assert.equal(node.textContent, reading);
  }
  expectReading('-57 dBm · 75%');
  state.status.error = 'configd timeout'; expectReading('—');
  state.status.error = null; state.status.telemetry_stale = true; expectReading('—');
  state.status.telemetry_stale = false; context.sessionEpoch++; expectReading('—');
  state.networkEpoch++; expectReading('-57 dBm · 75%');
  context.Date.now = () => 12000; expectReading('—');
});

test('an old status poll cannot interrupt restart or a new login; current stale failures still reconnect', async () => {
  const end = source.indexOf('  async function start() {');
  const start = source.lastIndexOf('  setInterval(() => {', end);
  assert.ok(start >= 0 && end > start);
  const pollSource = source.slice(start, end);
  for (const mode of ['web', 'service']) for (const change of ['device', 'offline', 'login', 'fresh', 'restart', 'none']) {
    const status = deferred(), reconnects = [], disconnects = [], notices = [];
    let poll;
    const context = {
      state: { online: true, powerBusy: false, loginEpoch: null, mode, lastStatusAt: 0 },
      sessionEpoch: 1, webReconnect: null, document: { hidden: false }, Date: { now: () => 10000 },
      setInterval: (callback, delay) => { assert.equal(delay, 2000); poll = callback; },
      renderWifiSignal() {}, refreshStatus: () => status.promise,
      beginWebReconnect: error => reconnects.push(error.message),
      disconnectLan: (...args) => disconnects.push(args), networkFailure() {},
      cameraState: text => notices.push(text), toast: text => notices.push(text), explain: error => error.message
    };
    vm.runInNewContext(pollSource, context);
    poll();
    if (change === 'device') context.sessionEpoch++;
    if (change === 'offline') context.state.online = false;
    if (change === 'login') context.state.loginEpoch = 2;
    if (change === 'fresh') context.state.lastStatusAt = 9999;
    if (change === 'restart') context.state.powerBusy = true;
    status.reject(new Error('old connection closed')); await flush();
    assert.deepEqual(reconnects, change === 'none' ? ['old connection closed'] : []);
    assert.deepEqual(disconnects, []);
    assert.equal(notices.length, change === 'none' ? 2 : 0);
  }
});

test('web and native request replies from an old connection cannot update the current screen', async () => {
  for (const mode of ['web', 'service']) for (const changed of [true, false]) {
    const reply = deferred(), calls = [];
    const context = {
      state: { online: true, powerBusy: false, mode }, sessionEpoch: 7,
      standUpTask: null, updater: null, servos: { locked: false }, cancelPhoneInput() {},
      webBackend: { request: (...args) => { calls.push(['web', ...args]); return reply.promise; } },
      native: (...args) => { calls.push(['native', ...args]); return reply.promise; }
    };
    vm.runInNewContext(fragment('  async function request(method, path, body, phoneToken) {', '  const post =')
      + ';globalThis.run = request;', context);
    let screen = 'current-device';
    const result = context.run('GET', '/api/models').then(value => { screen = value; return value; });
    const rejected = changed ? assert.rejects(result, /连接已切换/) : null;
    if (changed) context.sessionEpoch++;
    const data = { ok: true, items: ['returned-model'] };
    reply.resolve(data);
    if (rejected) { await rejected; assert.equal(screen, 'current-device'); }
    else { assert.equal(await result, data); assert.equal(screen, data); }
    assert.equal(calls.length, 1);
    assert.equal(calls[0][0], mode === 'web' ? 'web' : 'native');
  }
});

test('a failed old control RPC cannot reset a new device, new command or joystick owner', async () => {
  for (const mode of ['web', 'service']) for (const owner of ['voice', 'manual'])
    for (const change of ['device', 'operation', 'owner', 'none']) {
      const reply = deferred(), resets = [], token = { epoch: 1 };
      const context = {
        state: { mode, online: true, foreground: true, powerBusy: false }, sessionEpoch: 1, controlEpoch: 0,
        phoneCommandTask: token, standUpTask: null, updater: null, servos: { locked: false },
        manual: { generation: 0 }, phoneMotion: null, centered: () => true, cancelPhoneInput() {}, cancelStandUp() {},
        resetPads: () => resets.push('reset'), webBackend: { control: () => reply.promise },
        C: { coordinatedControl: () => reply.promise }, rtc: {}, native() {}, request() {}
      };
      vm.runInNewContext(fragment('  function assertPhoneCommand(task) {', '  function availableButton(')
        + fragment('  const post = (path, body, phoneToken) => {', '  async function busy(')
        + ';globalThis.postControl = post;', context);
      const pending = context.postControl('/api/control', { kind: owner === 'voice' ? 'mouth' : 'manual' }, owner === 'voice' ? token : undefined);
      const rejected = assert.rejects(pending, /late RPC failure/);
      if (change === 'device') context.sessionEpoch++;
      if (change === 'operation') context.controlEpoch++;
      if (change === 'owner') {
        if (owner === 'voice') context.phoneCommandTask = null;
        else context.manual.generation++;
      }
      reply.reject(new Error('late RPC failure')); await rejected;
      assert.equal(resets.length, owner === 'voice' && change === 'none' ? 1 : 0, `${mode}/${owner}/${change}`);
    }
});

test('a queued service envelope cannot send old control after restart, release or connection change', async () => {
  for (const kind of ['manual', 'mouth']) for (const change of ['restart', 'connection', 'none', ...(kind === 'manual' ? ['release'] : [])]) {
    const envelope = deferred(), sends = [], resets = [];
    const context = {
      state: { mode: 'service', online: true, foreground: true, powerBusy: false }, sessionEpoch: 1, controlEpoch: 0,
      standUpTask: null, updater: null, servos: { locked: false }, manual: { generation: 1 },
      cancelPhoneInput() {}, cancelStandUp() {}, resetPads: () => resets.push('reset'),
      C: require('../duck-core.js'),
      rtc: { isOpen: () => true, rpc: async (method, body) => { sends.push({method, body}); return {ok:true}; } },
      native: (op) => { assert.equal(op, 'controlEnvelope'); return envelope.promise; },
      request: () => { throw new Error('A cancelled envelope cannot fall back to HTTP'); },
    };
    vm.runInNewContext(fragment('  const post = (path, body, phoneToken) => {', '  async function busy(')
      + ';globalThis.postControl = post;', context);
    const pending = context.postControl('/api/control', { kind });
    const rejected = change === 'none' ? null : assert.rejects(pending, /控制已取消/);
    if (change === 'restart') context.state.powerBusy = true;
    if (change === 'connection') context.sessionEpoch++;
    if (change === 'release') context.manual.generation++;
    envelope.resolve({token:'old', command:{kind, seq:1}});
    if (rejected) { await rejected; assert.deepEqual(sends, []); }
    else { await pending; assert.deepEqual(sends, [{method:'app.control', body:{token:'old', command:{kind, seq:1}}}]); }
    if (change === 'connection') assert.deepEqual(resets, [], 'A stale reply cannot reset the new device');
  }
});
