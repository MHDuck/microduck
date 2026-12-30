'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { DuckWebBackend } = require('../web-backend.js');

class FakeRTC {
  constructor() { this.calls = []; this.listeners = new Set(); this.speech = { accepted: true, available: true, enabled: false, state: 'off', reason: '' }; }
  async waitOpen(timeout) { assert.equal(timeout, 20000); }
  isOpen() { return true; }
  onNotification(listener) { this.listeners.add(listener); return () => this.listeners.delete(listener); }
  notify(method, params) { for (const listener of this.listeners) listener(method, params); }
  async rpc(method, params) {
    this.calls.push([method, params]);
    switch (method) {
      case 'system.info': return { name: '小鸭', serial: 'duck-test', uptime_seconds: 5 };
      case 'robot.subscribe': return { accepted: true, walk: 'walking.onnx', stand: 'standup.onnx', ground_pick: 'pick.onnx' };
      case 'robot.health': return { healthy: true, imu: { ready: true }, torque_off: true, battery: { volts: 7.5, percent: 65, source: 'power_board' }, power_board: { connected: true, volts: 7.5, shutdown_requested: false, shutdown_acknowledged: false }, cpu_temp_c: 43 };
      case 'robot.mode': return { mode: 'walk' };
      case 'net.status': return { state: 'connected', ssid: 'test-net', ip4: '192.168.3.130' };
      case 'robot.speech':
        if (typeof params.enabled === 'boolean') this.speech = { ...this.speech, enabled: params.enabled, state: params.enabled ? 'starting' : 'off' };
        return { ...this.speech };
      case 'robot.vision': return { accepted: true, available: false, enabled: false, state: 'reserved', reason: '视觉识别为预留功能' };
      case 'system.reboot': return { in_seconds: 3 };
      case 'robot.audio':
        if (!this.audio) throw Object.assign(new Error('old firmware'), { code: -32601 });
        if (params.op === 'play') this.audio = { ...this.audio, playing: params.tag || params.file_id, mouth: params.mouth, state: 'playing' };
        if (params.op === 'stop') this.audio = { ...this.audio, playing: null, mouth: false, state: 'idle' };
        return { ...this.audio };
      default: return { accepted: true };
    }
  }
}

test('Rust fork and SE9 keep separate models, gestures, audio and Wi-Fi polling', async () => {
  for (const se9 of [true, false]) {
    const rtc = new FakeRTC(), rpc = rtc.rpc.bind(rtc), requests = [];
    const network = { state: 'connected', ssid: 'Lab', signal: 75, rssi_dbm: -60 };
    const backend = new DuckWebBackend(rtc, async (method, path) => {
      requests.push(path); return { items: [], overrides: {}, uploads: true };
    });
    rtc.audio = { available: true, mouth_audio: true, stop_supported: true, state: 'idle',
      ...(se9 ? { mouth_idle: true } : { file_audio: true, builtin_overrides: true }) };
    rtc.rpc = async (name, params) => {
      const value = await rpc(name, params);
      if (name === 'system.info') return { ...value, serial: 'AABBCCDDEEFF',
        ...(se9 ? { platform: 'esp32s3', variant: 'se9', axes: 9 } : {}) };
      if (name === 'robot.subscribe' && se9) return { stand: 'fixed_crouch', walk: 'se9', roller: 'se9' };
      if (name === 'robot.mode') return { mode: 'roller' };
      if (name === 'robot.health' && se9) return { ...value, network };
      if (name === 'net.status') return network;
      if (name === 'robot.speech') return { available: false, enabled: false, state: 'unavailable' };
      return value;
    };
    await backend.initialize();
    assert.equal(backend.se9, se9);
    assert.equal(backend.rust, !se9);
    assert.equal(backend.directJoystick, se9);
    assert.deepEqual(requests, se9 ? [] : ['/api/audio']);
    assert.equal(backend.capabilities.idleMouthAudio, se9);
    assert.equal(backend.capabilities.audioFiles, !se9);
    rtc.calls = [];
    const status = await backend.refreshStatus(true);
    assert.equal(status.network.rssi_dbm, -60);
    assert.equal(rtc.calls.some(([name]) => name === 'net.status'), !se9);
    if (se9) await backend.control({ kind: 'gesture', action: 'shake' });
    else {
      await assert.rejects(backend.control({ kind: 'gesture', action: 'shake' }), /不支持/);
      await backend.control({ kind: 'action', action: 'kick_left' });
    }
    assert.deepEqual(rtc.calls.filter(([name]) => name === 'robot.do'),
      [['robot.do', { skill: se9 ? 'shake' : 'kick_left' }]]);
    backend.close();
  }
});

test('upstream Rust accepts named skills, basic enable and seven legacy sounds without client mouth writes', async () => {
  const rtc = new FakeRTC(), rpc = rtc.rpc.bind(rtc), backend = new DuckWebBackend(rtc);
  rtc.rpc = async (name, params) => {
    const value = await rpc(name, params);
    if (name === 'robot.subscribe') return { accepted: true, walk: 'walk.onnx', stand: 'stand.onnx', skills: ['kick_right'] };
    if (['robot.speech', 'robot.vision'].includes(name)) throw Object.assign(new Error('unknown method'), {code: -32601});
    return value;
  };
  const status = await backend.initialize();
  assert.ok(backend.upstreamRust && !backend.se9);
  assert.equal(status.models.slots.kick_right.id, 'kick_right');
  assert.equal(status.models.slots.kick_left.id, null);
  assert.equal(status.audio.tags.length, 7);
  assert.ok(!status.audio.tags.includes('laugh'));
  rtc.calls = [];
  await backend.request('POST', '/api/audio/play', { tag: 'chirp', mouth: false });
  assert.deepEqual(rtc.calls, [['robot.speech',{}], ['robot.sound', {tag:'chirp'}]]);
  await backend.control({kind:'enable'});
  assert.deepEqual(rtc.calls.filter(([name]) => name === 'robot.enable'), [['robot.enable',{on:true, toggle:false}]]);
  backend.close();
});

test('upstream Rust omits empty skills and can enable a walk-only policy after health checks', async () => {
  const rtc = new FakeRTC(), rpc = rtc.rpc.bind(rtc), backend = new DuckWebBackend(rtc);
  const models = { accepted: true, walk: 'roller.onnx' };
  let healthy = true;
  rtc.rpc = async (name, params) => {
    const value = await rpc(name, params);
    if (name === 'robot.subscribe') return models;
    if (name === 'robot.mode') return { mode: 'roller' };
    if (name === 'robot.health') return { ...value, healthy };
    if (['robot.speech', 'robot.vision'].includes(name)) throw Object.assign(new Error('unknown method'), {code: -32601});
    return value;
  };
  const status = await backend.initialize();
  assert.ok(backend.upstreamRust && !backend.se9 && !backend.directJoystick);
  assert.equal(status.audio.tags.length, 7);
  rtc.calls = [];
  await backend.control({kind: 'enable'});
  assert.deepEqual(rtc.calls.filter(([name]) => name === 'robot.enable'), [['robot.enable', {on: true, toggle: false}]]);
  rtc.calls = [];
  healthy = false;
  await assert.rejects(backend.control({kind: 'enable'}), /未就绪/);
  healthy = true;
  models.unavailable = '加载失败';
  await assert.rejects(backend.control({kind: 'enable'}), /加载失败/);
  delete models.unavailable;
  delete models.walk;
  await assert.rejects(backend.control({kind: 'enable'}), /未配置运动策略/);
  assert.ok(!rtc.calls.some(([name]) => name === 'robot.enable'));
  backend.close();
});

test('web initialization queries actual RPCs only and does not send movement or enable features', async () => {
  const rtc = new FakeRTC(); const backend = new DuckWebBackend(rtc);
  const status = await backend.initialize();
  assert.deepEqual(rtc.calls.map(([method]) => method), ['system.info', 'robot.subscribe', 'robot.mode', 'robot.health', 'net.status', 'robot.speech', 'robot.vision', 'robot.audio']);
  assert.deepEqual(rtc.calls[1], ['robot.subscribe', { hz: 2 }]);
  assert.deepEqual(rtc.calls[5], ['robot.speech', {}]);
  assert.equal(status.name, '小鸭'); assert.equal(status.serial, 'duck-test');
  assert.equal(status.health.battery.percent, 65);
  assert.equal(status.health.battery.source, 'power_board');
  assert.equal(status.health.power_board.connected, true);
  assert.equal(status.health.power_board.shutdown_acknowledged, false);
  assert.equal(status.models.slots.walk.path, 'walking.onnx');
  assert.equal(status.models.slots.kick_left.path, null);
  assert.deepEqual(status.models.items, []);
  assert.equal(status.capabilities.uploads, false);
  assert.equal(status.capabilities.modelsManage, false);
  assert.equal(status.capabilities.detection, false);
  assert.equal(status.telemetry_stale, true);
  rtc.notify('robot.state', { t: 1, policy: 'held', safety: { limp: true } });
  assert.equal(backend.status().telemetry_stale, false);
  assert.equal(backend.status().state.policy, 'held');
  backend.close(); assert.equal(rtc.listeners.size, 0);
});

test('power operations validate actions and send existing board RPCs once, then lock future writes', async () => {
  for (const action of ['reboot', 'shutdown']) {
    const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc);
    await assert.rejects(backend.request('POST', '/api/system/power', { action: 'restart;rm' }), /无效/);
    assert.deepEqual(rtc.calls, []);
    const result = await backend.request('POST', '/api/system/power', { action });
    assert.equal(result.accepted, true);
    assert.deepEqual(rtc.calls, [['robot.stop', {}], [action === 'reboot' ? 'system.reboot' : 'robot.shutdown', {}]]);
    await assert.rejects(backend.request('POST', '/api/system/power', { action }), /电源操作/);
    await assert.rejects(backend.control({ kind: 'mouth', open: 1 }), /电源操作/);
    await assert.rejects(backend.request('POST', '/api/audio/play', { tag: 'greet' }), /电源操作/);
    assert.equal(rtc.calls.length, 2);
  }
});

test('power submission cancels audio waiting on speech status, and lost replies are never retried', async () => {
  const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc), original = rtc.rpc.bind(rtc);
  let speech;
  rtc.rpc = (method, params) => method === 'robot.speech' ? new Promise(resolve => { speech = resolve; }) : original(method, params);
  const audio = backend.request('POST', '/api/audio/play', { tag: 'laugh' });
  const cancelled = assert.rejects(audio, /播放已取消/);
  await backend.request('POST', '/api/system/power', { action: 'shutdown' });
  speech({ accepted: true, available: true, enabled: false, state: 'off' }); await cancelled;
  assert.deepEqual(rtc.calls, [['robot.stop', {}], ['robot.shutdown', {}]]);
  const lost = new DuckWebBackend({ rpc: async () => { throw new Error('link lost'); } });
  await assert.rejects(lost.request('POST', '/api/system/power', { action: 'reboot' }), /link lost/);
  await assert.rejects(lost.request('POST', '/api/system/power', { action: 'reboot' }), /电源操作/);
});

test('manual/release/stop/head/mouth/actions use the existing semantic RPCs', async () => {
  const rtc = new FakeRTC(); const backend = new DuckWebBackend(rtc);
  await backend.initialize(); rtc.calls = [];
  await backend.control({ kind: 'manual', vx: .2 });
  await backend.control({ kind: 'release' });
  await backend.control({ kind: 'stop' });
  await backend.control({ kind: 'head', head: { head_yaw: .3 } });
  await backend.control({ kind: 'mouth', open: .5 });
  await backend.control({ kind: 'action', action: 'kick_left' });
  assert.deepEqual(rtc.calls, [
    ['robot.move', { vx: .2, vy: 0, vyaw: 0 }], ['robot.move', { vx: 0, vy: 0, vyaw: 0 }],
    ['robot.stop', {}], ['robot.head', { neck_pitch: 0, head_pitch: 0, head_yaw: .3, head_roll: 0 }],
    ['robot.mouth', { open: .5 }], ['robot.do', { skill: 'kick_left' }]
  ]);
});

function timedSkillFixture() {
  const rtc = new FakeRTC();
  const backend = new DuckWebBackend(rtc);
  backend.mode = { mode: 'walk' };
  backend.health = { healthy: true, imu: { ready: true }, torque_off: false };
  backend.models = { handstand: 'handstand.onnx', hop_stable: 'hop_stable.onnx' };
  const state = (t, policy = 'stand', gz = -1) => rtc.notify('robot.state', {
    t, policy, safety: { gravity: [0, 0, gz] }, move: { applied: [0, 0, 0] }
  });
  state(1);
  return { rtc, backend, state };
}

test('the 8080 model library keeps timed skill availability from robot.subscribe', () => {
  const { backend } = timedSkillFixture();
  backend.modelLibrary = { slots: { walk: { id: 'walk', path: 'configured.onnx' } } };
  assert.equal(backend.modelStatus().slots.walk.path, 'configured.onnx');
  assert.equal(backend.modelStatus().slots.handstand.path, 'handstand.onnx');
  assert.equal(backend.modelStatus().slots.hop_stable.path, 'hop_stable.onnx');
  backend.models = {};
  assert.equal(backend.modelStatus().slots.handstand.path, null);
  backend.close();
});

test('8080 timed skills dispatch once, heartbeat only while active and stop on explicit request', async t => {
  const { rtc, backend, state } = timedSkillFixture();
  t.after(() => backend.close());
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const neutral = { vx: 0, vy: 0, vyaw: 0 };
  assert.deepEqual((await backend.control({ kind: 'action', action: 'handstand' })).motion,
    { accepted: true, action: 'handstand' });
  state(2, 'handstand_setup');
  await backend.control({ kind: 'release' });
  t.mock.timers.tick(100);
  await Promise.resolve(); await Promise.resolve();
  assert.deepEqual(rtc.calls, [['robot.speech', {}], ['robot.move', neutral],
    ['robot.do', { skill: 'handstand' }], ['robot.move', neutral], ['robot.move', neutral]]);
  await backend.control({ kind: 'stop' });
  t.mock.timers.tick(200);
  assert.deepEqual(rtc.calls.at(-1), ['robot.stop', {}]);
  assert.equal(rtc.calls.length, 6);

  state(3);
  await backend.control({ kind: 'action', action: 'hop_stable' });
  state(4, 'hop_stable');
  state(5);
  t.mock.timers.tick(200);
  assert.deepEqual(rtc.calls.slice(6), [['robot.speech', {}], ['robot.move', neutral],
    ['robot.do', { skill: 'hop_stable' }]]);
});

test('8080 timed skills refuse old firmware, wrong posture and stop while a request is pending', async t => {
  const { rtc, backend, state } = timedSkillFixture();
  t.after(() => backend.close());
  delete backend.models.hop_stable;
  await assert.rejects(backend.control({ kind: 'action', action: 'hop_stable' }), /动作模型/);
  state(2, 'stand', 1);
  await assert.rejects(backend.control({ kind: 'action', action: 'handstand' }), /站稳/);
  state(3);
  const rpc = rtc.rpc.bind(rtc);
  let respond;
  rtc.rpc = (method, params) => method === 'robot.move'
    ? new Promise(resolve => { respond = resolve; }) : rpc(method, params);
  const pending = backend.control({ kind: 'action', action: 'handstand' });
  const cancelled = assert.rejects(pending, /已取消/);
  while (!respond) await Promise.resolve();
  await backend.control({ kind: 'stop' });
  respond({ accepted: true });
  await cancelled;
  assert(!rtc.calls.some(([method]) => method === 'robot.do'));
});

test('8080 timed motion stops refreshing on stale telemetry and link loss', async t => {
  const { rtc, backend } = timedSkillFixture();
  t.after(() => backend.close());
  t.mock.timers.enable({ apis: ['Date', 'setTimeout'], now: Date.now() });
  await backend.control({ kind: 'action', action: 'handstand' });
  t.mock.timers.tick(1600);
  await Promise.resolve();
  assert.deepEqual(rtc.calls.map(call => call[0]), ['robot.speech', 'robot.move', 'robot.do', 'robot.stop']);
  assert.equal(backend.timedSkill, null);

  rtc.calls = [];
  rtc.notify('robot.state', { t: 2, policy: 'stand', safety: { gravity: [0, 0, -1] }, move: { applied: [0, 0, 0] } });
  await backend.control({ kind: 'action', action: 'hop_stable' });
  rtc.isOpen = () => false;
  t.mock.timers.tick(100);
  assert.deepEqual(rtc.calls.map(call => call[0]), ['robot.speech', 'robot.move', 'robot.do']);
  assert.equal(backend.timedSkill, null);
});

test('standup retains explicit enable while init uses its independent existing RPC', async () => {
  const rtc = new FakeRTC(); const backend = new DuckWebBackend(rtc);
  await backend.control({ kind: 'enable' }); await backend.control({ kind: 'init' }); await backend.control({ kind: 'relax' });
  const sequence = [['robot.health', {}], ['robot.subscribe', { hz: 2 }], ['robot.stop', {}],
    ['robot.enable', { on: true, toggle: false, stand_up: true, ignore_protection: true }]];
  assert.deepEqual(rtc.calls, [...sequence, ['robot.stop', {}], ['robot.init', {}], ['robot.relax', {}]]);
});

test('mode switch stops before submitting once and waits for actual mode telemetry', async () => {
  const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc);
  await backend.initialize(); rtc.calls = [];
  const result = await backend.control({ kind: 'mode', mode: 'roller' });
  assert.deepEqual(rtc.calls, [['robot.speech', {}], ['robot.stop', {}], ['robot.setMode', { mode: 'roller' }]]);
  assert.deepEqual(result.mode_switch, { accepted: true, target: 'roller' });
  assert.equal(backend.status().mode.mode, 'walk', 'accepted is not completion');
  const rpc = rtc.rpc.bind(rtc);
  rtc.rpc = async (method, params) => {
    const result = await rpc(method, params);
    return method === 'robot.mode' ? { mode: 'roller' } : method === 'robot.subscribe' ? { walk: 'rollerswalk_v1.0.onnx' } : result;
  };
  await backend.refreshStatus();
  assert.equal(backend.status().mode.mode, 'roller');
  assert.equal(backend.status().models.slots.walk.path, 'rollerswalk_v1.0.onnx');
});

test('mode switch rejects invalid targets, active voice, refusals and cancellation before submission', async () => {
  for (const mode of ['rollers', 'invalid', '', null]) {
    const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc);
    await assert.rejects(backend.control({ kind: 'mode', mode }), /运动模式无效/);
    assert.deepEqual(rtc.calls, []);
  }
  const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc);
  rtc.speech.enabled = true;
  await assert.rejects(backend.control({ kind: 'mode', mode: 'roller' }), /关闭板载语音/);
  assert.deepEqual(rtc.calls, [['robot.speech', {}]]);
  rtc.speech.enabled = false;
  const rpc = rtc.rpc.bind(rtc);
  rtc.rpc = async (method, params) => method === 'robot.setMode' ? { accepted: false, reason: 'model missing' } : rpc(method, params);
  await assert.rejects(backend.control({ kind: 'mode', mode: 'roller' }), /model missing/);
  let resolveSpeech;
  rtc.calls = [];
  rtc.rpc = (method, params) => method === 'robot.speech' ? new Promise(resolve => { resolveSpeech = resolve; }) : rpc(method, params);
  const switching = backend.control({ kind: 'mode', mode: 'roller' });
  const rejected = assert.rejects(switching, /切换已取消/);
  await backend.control({ kind: 'stop' });
  resolveSpeech(rtc.speech); await rejected;
  assert.deepEqual(rtc.calls, [['robot.stop', {}]]);
});

test('same-mode recovery refreshes cached model failure after switching finishes', async () => {
  const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc);
  await backend.initialize();
  backend.models.unavailable = 'old roller failure';
  let switching = true;
  const rpc = rtc.rpc.bind(rtc);
  rtc.rpc = async (method, params) => {
    const result = await rpc(method, params);
    if (method === 'robot.mode') return { mode: 'walk', switching };
    if (method === 'robot.health') return { healthy: !switching, reason: switching ? 'old roller failure' : null };
    return result;
  };
  rtc.calls = [];
  const waiting = await backend.refreshStatus();
  assert.equal(waiting.mode.switching, true);
  assert.equal(waiting.error, 'old roller failure');
  assert.equal(rtc.calls.some(([method]) => method === 'robot.subscribe'), false);
  switching = false;
  const recovered = await backend.refreshStatus();
  assert.equal(recovered.mode.switching, false);
  assert.equal(recovered.mode.mode, 'walk');
  assert.equal(recovered.error, null);
  assert.equal(rtc.calls.filter(([method]) => method === 'robot.subscribe').length, 1);
});

test('standup stops before motion for unhealthy IMU or missing/unavailable model', async () => {
  for (const [method, value, message] of [
    ['robot.health', { healthy: false, imu: { ready: true }, reason: 'bus offline' }, /bus offline/],
    ['robot.health', { healthy: true, imu: { ready: false } }, /IMU/],
    ['robot.health', { healthy: true }, /IMU/],
    ['robot.subscribe', { accepted: true }, /未配置起身模型/],
    ['robot.subscribe', { stand: 'stand.onnx', unavailable: 'model load failed' }, /model load failed/],
    ['robot.subscribe', { stand: ' ' }, /未配置起身模型/],
    ['robot.subscribe', { stand: 'none' }, /未配置起身模型/],
    ['robot.subscribe', { stand: 'NONE' }, /未配置起身模型/]
  ]) {
    const rtc = new FakeRTC(), original = rtc.rpc.bind(rtc), backend = new DuckWebBackend(rtc);
    rtc.rpc = async (name, params) => { const result = await original(name, params); return name === method ? value : result; };
    await assert.rejects(backend.control({ kind: 'enable' }), message);
    assert.equal(rtc.calls.some(([name]) => ['robot.stop', 'robot.enable', 'robot.init'].includes(name)), false);
    assert.equal(backend.standUpActive, false);
  }
});

test('old protocol compatibility removes only the explicitly rejected field and submits at most twice', async () => {
  for (const message of ['unknown field `ignore_protection`, expected `on`', 'unknown field ignore_protection']) {
    const rtc = new FakeRTC(), original = rtc.rpc.bind(rtc), progress = [];
    let submitted = 0;
    rtc.rpc = async (name, params) => {
      const result = await original(name, params);
      if (name === 'robot.enable' && 'ignore_protection' in params) throw Object.assign(new Error(message), { code: -32602 });
      return result;
    };
    await DuckWebBackend.standUp(rtc.rpc.bind(rtc), { progress: text => progress.push(text), submitted: () => submitted++ });
    assert.deepEqual(rtc.calls.filter(([name]) => name === 'robot.enable'), [
      ['robot.enable', { on: true, toggle: false, stand_up: true, ignore_protection: true }],
      ['robot.enable', { on: true, toggle: false, stand_up: true }]
    ]);
    assert.equal(submitted, 1); assert.match(progress.at(-1), /兼容/);
    assert.equal(rtc.calls.filter(([name]) => name === 'robot.stop').length, 1);
  }
});

test('standup never retries ambiguous failures, refusals, unrelated fields or malformed acknowledgements', async () => {
  for (const failure of [
    new Error('timeout'), Object.assign(new Error('unknown field `ignore_protection`'), { code: -32603 }),
    Object.assign(new Error('unknown field `stand_up`'), { code: -32602 }),
    Object.assign(new Error('unknown field `ignore_protection_extra`'), { code: -32602 }),
    { accepted: false, reason: 'safety protection latched' }, {}, null
  ]) {
    const rtc = new FakeRTC(), original = rtc.rpc.bind(rtc), backend = new DuckWebBackend(rtc);
    rtc.rpc = async (name, params) => {
      const result = await original(name, params);
      if (name !== 'robot.enable') return result;
      if (failure instanceof Error) throw failure;
      return failure;
    };
    await assert.rejects(backend.control({ kind: 'enable' }));
    assert.equal(rtc.calls.filter(([name]) => name === 'robot.enable').length, 1);
    assert.equal(rtc.calls.some(([name]) => name === 'robot.init'), false);
  }
  const rtc = new FakeRTC(), original = rtc.rpc.bind(rtc);
  rtc.rpc = async (name, params) => {
    const result = await original(name, params);
    if (name === 'robot.enable') throw Object.assign(new Error('unknown field `ignore_protection`'), { code: -32602 });
    return result;
  };
  await assert.rejects(DuckWebBackend.standUp(rtc.rpc.bind(rtc)), /unknown field/);
  assert.equal(rtc.calls.filter(([name]) => name === 'robot.enable').length, 2);
});

test('cancelling any pending standup step prevents the next RPC and compatibility retry', async () => {
  for (const pendingMethod of ['robot.health', 'robot.subscribe', 'robot.stop', 'robot.enable']) {
    const rtc = new FakeRTC(), original = rtc.rpc.bind(rtc), backend = new DuckWebBackend(rtc);
    let finish;
    const reached = new Promise(resolve => {
      rtc.rpc = async (name, params) => {
        const result = await original(name, params);
        if (name !== pendingMethod) return result;
        return new Promise((accept, reject) => { finish = () => name === 'robot.enable'
          ? reject(Object.assign(new Error('unknown field `ignore_protection`'), { code: -32602 })) : accept(result); resolve(); });
      };
    });
    const pending = backend.standUp();
    const rejected = assert.rejects(pending, error => error.code === 'CANCELLED');
    await reached;
    const count = rtc.calls.length;
    backend.cancelStandUp(); finish(); await rejected;
    assert.equal(rtc.calls.length, count); assert.equal(backend.standUpActive, false);
  }
});

test('stop, relax, power, voice and disposal cancel a pending standup; duplicates and motion are blocked', async () => {
  for (const cancel of [
    b => b.control({ kind: 'stop' }), b => b.control({ kind: 'relax' }),
    b => b.request('POST', '/api/system/power', { action: 'shutdown' }),
    b => b.request('POST', '/api/voice', { enabled: false }), b => b.dispose()
  ]) {
    const rtc = new FakeRTC(), original = rtc.rpc.bind(rtc), backend = new DuckWebBackend(rtc);
    backend.capabilities.voice = true;
    let answer;
    rtc.rpc = (name, params) => name === 'robot.health' ? new Promise(resolve => { answer = resolve; }) : original(name, params);
    const pending = backend.control({ kind: 'enable' });
    const rejected = assert.rejects(pending, error => error.code === 'CANCELLED');
    await assert.rejects(backend.control({ kind: 'init' }), /起身请求正在处理/);
    await assert.rejects(backend.control({ kind: 'manual', vx: .1 }), /起身请求正在处理/);
    await cancel(backend);
    answer({ healthy: true, imu: { ready: true } }); await rejected;
    assert.equal(rtc.calls.some(([name]) => name === 'robot.enable'), false);
  }
});

test('an external UI cancellation at submitted callback sends no enable request', async () => {
  const rtc = new FakeRTC(); let current = true;
  await assert.rejects(DuckWebBackend.standUp(rtc.rpc.bind(rtc), {
    current: () => current, submitted: () => { current = false; }
  }), error => error.code === 'CANCELLED');
  assert.deepEqual(rtc.calls.map(([method]) => method), ['robot.health', 'robot.subscribe', 'robot.stop']);
});

test('voice enabled refuses nonzero manual without secretly disabling voice; stop and release remain usable', async () => {
  const rtc = new FakeRTC(); const backend = new DuckWebBackend(rtc);
  await backend.initialize();
  await backend.request('POST', '/api/voice', { enabled: true }); rtc.calls = [];
  await assert.rejects(backend.control({ kind: 'manual', vx: .1 }), /不支持语音与摇杆同时仲裁/);
  assert.deepEqual(rtc.calls, []);
  assert.equal(rtc.speech.enabled, true);
  await backend.control({ kind: 'release' }); await backend.control({ kind: 'stop' });
  assert.deepEqual(rtc.calls, [['robot.move', { vx: 0, vy: 0, vyaw: 0 }], ['robot.stop', {}]]);
});

test('unsupported model/audio/detection management never pretends success or sends RPC', async () => {
  const rtc = new FakeRTC(); const backend = new DuckWebBackend(rtc);
  for (const [method, path, body] of [
    ['POST', '/api/models', {}], ['POST', '/api/models/apply', {}], ['DELETE', '/api/models/id', {}],
    ['POST', '/api/audio', {}], ['POST', '/api/audio/play', { id: 'file-id' }], ['POST', '/api/audio/play', { tag: 'laugh', mouth: true }],
    ['POST', '/api/audio/stop', {}], ['DELETE', '/api/audio/id', {}], ['POST', '/api/detection', { enabled: true }]
  ]) await assert.rejects(backend.request(method, path, body), error => error.code === 'UNSUPPORTED');
  assert.deepEqual(rtc.calls, []);
});

test('concurrent model reads share bounded retries and busy writes never retry', async () => {
  const calls = [], library = { models_manage: true, items: [{ id: 'custom' }], slots: {}, training: 'custom', rollback_available: true };
  const backend = new DuckWebBackend(new FakeRTC(), null, async method => {
    calls.push(method);
    if (calls.length === 1) throw new Error('目标 http://duck:8080/api/models，阶段：请求 /api/models，路由：Wi-Fi。模型维护正在进行');
    if (calls.length === 3) return library;
    return { error: '模型库正在刷新，请稍后重试' };
  });
  const read = () => backend.request('GET', '/api/models');
  const [first, second] = await Promise.all([read(), read()]);
  assert.deepEqual(calls, ['GET', 'GET', 'GET']);
  assert.equal(first.items, library.items);
  assert.equal(second.items, library.items);
  await assert.rejects(read(), /模型库正在刷新/);
  assert.equal(calls.length, 6);
  assert.equal(backend.modelStatus().items, library.items);
  assert.equal(backend.capabilities.modelsManage, true);
  backend.modelLibraryRequest = async method => { calls.push(method); throw new Error('模型维护正在进行'); };
  await assert.rejects(backend.request('POST', '/api/models/apply', { rollback: true }), /模型维护正在进行/);
  assert.deepEqual(calls.slice(6), ['POST']);
  backend.close();
});

test('disposing a model read cancels its retry without touching the next refresh', async () => {
  let calls = 0;
  const backend = new DuckWebBackend(new FakeRTC(), null, async () => {
    if (++calls === 1) throw new Error('模型维护正在进行');
    return { models_manage: true, items: [], slots: {}, training: 'new' };
  });
  const old = backend.refreshModelLibrary();
  await Promise.resolve();
  backend.dispose();
  assert.equal((await backend.refreshModelLibrary()).training, 'new');
  await old;
  assert.equal(calls, 2);
  assert.equal(backend.modelStatus().training, 'new');
  backend.close();
});

test('8080 ONNX library exposes configured slots and forwards only valid mutations', async () => {
  const rtc = new FakeRTC(), calls = [];
  const id = '0123456789abcdef01234567';
  const library = { models_manage: true, items: [{ id, slot: 'roller' }], slots: { roller: { path: 'roller.onnx' } },
    training: 'training-digest', rollback_available: true };
  const backend = new DuckWebBackend(rtc, null, async (method, path, body) => {
    calls.push([method, path, body]); return method === 'GET' ? library : { ok: true };
  });
  assert.equal((await backend.request('GET', '/api/models')).slots.roller.path, 'roller.onnx');
  assert.equal(backend.capabilities.modelsManage, true);
  await backend.request('POST', '/api/models/apply', { slot: 'roller', id });
  await backend.request('POST', '/api/models/apply', { rollback: true });
  await backend.request('DELETE', '/api/models/' + id);
  assert.deepEqual(calls.map(([method, path]) => [method, path]), [
    ['GET','/api/models'], ['POST','/api/models/apply'], ['POST','/api/models/apply'], ['DELETE','/api/models/' + id]]);
  library.items[0].rollback_protected = true;
  await assert.rejects(backend.request('DELETE', '/api/models/' + id), /不可删除/);
  await assert.rejects(backend.request('POST', '/api/models/apply', { slot: 'walk', id }), /可应用/);
  library.items[0].in_use = true;
  await assert.rejects(backend.request('POST', '/api/models/apply', { slot: 'roller', id }), /可应用/);
  library.recovery = '上次模型切换中断';
  await backend.request('POST', '/api/models/apply', { slot: 'roller', id });
  await assert.rejects(backend.request('DELETE', '/api/models/' + id), /不可删除/);
  delete library.recovery;
  library.items[0].needs_named_path = true;
  await backend.request('POST', '/api/models/apply', { slot: 'roller', id });
  assert.deepEqual(calls.at(-1), ['POST', '/api/models/apply', { slot: 'roller', id }]);
  await assert.rejects(backend.request('DELETE', '/api/models/' + id), /不可删除/);
  backend.modelLibraryRequest = async () => { throw new Error('模型库暂时不可用'); };
  const degraded = await backend.request('GET', '/api/models');
  assert.equal(backend.capabilities.modelsManage, false);
  assert.match(degraded.reason, /暂时不可用/);
  assert.equal(degraded.rollback_available, false);
  await assert.rejects(backend.request('POST', '/api/models/apply', { rollback: true }), /暂时不可用/);
  assert.deepEqual(rtc.calls, []);
});

test('built-in sound-only playback sends no mouth or enable command and reports no invented completion', async () => {
  const rtc = new FakeRTC(); const backend = new DuckWebBackend(rtc);
  const result = await backend.request('POST', '/api/audio/play', { tag: 'laugh', mouth: false });
  assert.deepEqual(rtc.calls, [['robot.speech', {}], ['robot.sound', { tag: 'laugh' }]]);
  assert.equal(result.audio.playing, null);
  assert.equal(result.audio.playback_state, 'unknown');
  rtc.speech.enabled = true; rtc.calls = [];
  await assert.rejects(backend.request('POST', '/api/audio/play', { tag: 'greet' }), /无法在播放时自动暂停识别/);
  assert.deepEqual(rtc.calls, [['robot.speech', {}]]);
});

test('new audio capability is discovered read-only; board owns envelope and stop, pure playback never sends a mouth RPC', async () => {
  const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc);
  rtc.audio = { accepted: true, available: true, mouth_audio: true, stop_supported: true, playing: null, mouth: false, state: 'idle' };
  await backend.initialize();
  assert.ok(rtc.calls.some(([method, params]) => method === 'robot.audio' && params.op === 'status'));
  assert.equal(rtc.calls.some(([method, params]) => method === 'robot.audio' && params.op !== 'status'), false);
  assert.equal(backend.capabilities.mouthAudio, true); assert.equal(backend.capabilities.audioStop, true);
  rtc.calls = [];
  const playing = await backend.request('POST', '/api/audio/play', { tag: 'greet', mouth: true });
  assert.equal(playing.audio.mouth, true); assert.deepEqual(playing.audio.playing, { tag: 'greet' });
  assert.deepEqual(rtc.calls, [['robot.speech', {}], ['robot.audio', { op: 'play', tag: 'greet', mouth: true }]]);
  await backend.request('POST', '/api/audio/stop', {});
  assert.equal(backend.audioStatus().playing, null);
  await backend.request('POST', '/api/audio/play', { tag: 'laugh', mouth: false });
  await backend.request('POST', '/api/audio/stop', {});
  assert.equal(rtc.calls.some(([method]) => method === 'robot.mouth' || method === 'robot.enable'), false);
  assert.ok(rtc.calls.some(([method, params]) => method === 'robot.audio' && params.op === 'play' && params.mouth === false));
});

test('manual mouth reads current playback, stops linked audio then applies; pure audio continues', async () => {
  const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc);
  rtc.audio = { accepted: true, available: true, mouth_audio: true, stop_supported: true, playing: null, mouth: false, state: 'idle' };
  await backend.initialize();
  // Another client can start playback after our last status snapshot.
  rtc.audio = { ...rtc.audio, playing: 'greet', mouth: true, state: 'playing' }; rtc.calls = [];
  await backend.control({ kind: 'mouth', open: 1 });
  assert.deepEqual(rtc.calls, [['robot.audio', { op: 'status' }], ['robot.audio', { op: 'stop' }], ['robot.mouth', { open: 1 }]]);
  rtc.audio = { ...rtc.audio, playing: 'greet', mouth: false, state: 'playing' }; rtc.calls = [];
  await backend.control({ kind: 'mouth', open: 0 });
  assert.deepEqual(rtc.calls, [['robot.audio', { op: 'status' }], ['robot.mouth', { open: 0 }]]);
});

test('new audio playback prevents turning recognition on until playback is stopped', async () => {
  const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc);
  rtc.audio = { accepted: true, available: true, mouth_audio: true, stop_supported: true, playing: 'greet', mouth: false, state: 'playing' };
  await backend.initialize(); rtc.calls = [];
  await assert.rejects(backend.request('POST', '/api/voice', { enabled: true }), /先停止播放/);
  assert.deepEqual(rtc.calls, [['robot.audio', { op: 'status' }]]);
  await backend.request('POST', '/api/audio/stop', {});
  await backend.request('POST', '/api/voice', { enabled: true });
  assert.equal(rtc.speech.enabled, true);
});

test('a late mouth status cannot power the beak after relax, stop, pause cancellation or power submission', async () => {
  for (const cancellation of ['relax', 'stop', 'pause', 'power']) {
    const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc);
    rtc.audio = { accepted: true, available: true, mouth_audio: true, stop_supported: true, playing: null, mouth: false, state: 'idle' };
    await backend.initialize(); rtc.calls = [];
    const original = rtc.rpc.bind(rtc); let answer;
    rtc.rpc = (method, params) => method === 'robot.audio' && params.op === 'status' ? new Promise(resolve => { answer = resolve; }) : original(method, params);
    const mouth = backend.control({ kind: 'mouth', open: 1 });
    const cancelled = assert.rejects(mouth, /嘴部指令已取消/);
    if (cancellation === 'pause') backend.cancelMouth();
    else if (cancellation === 'power') await backend.request('POST', '/api/system/power', { action: 'shutdown' });
    else await backend.control({ kind: cancellation });
    answer({ ...rtc.audio }); await cancelled;
    assert.equal(rtc.calls.some(([method]) => method === 'robot.mouth'), false, cancellation + ' must cancel pending mouth writes');
  }
});

test('audio stop cancels a play awaiting speech and late status does not restore stopped playback', async () => {
  const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc);
  rtc.audio = { accepted: true, available: true, mouth_audio: true, stop_supported: true, playing: null, mouth: false, state: 'idle' };
  await backend.initialize(); rtc.calls = [];
  const original = rtc.rpc.bind(rtc); let answerSpeech, answerStatus;
  rtc.rpc = (method, params) => {
    if (method === 'robot.speech') return new Promise(resolve => { answerSpeech = resolve; });
    if (method === 'robot.audio' && params.op === 'status') return new Promise(resolve => { answerStatus = resolve; });
    return original(method, params);
  };
  const playing = backend.request('POST', '/api/audio/play', { tag: 'greet', mouth: true });
  const cancelled = assert.rejects(playing, /播放请求已取消/);
  const polling = backend.refreshAudio();
  await backend.request('POST', '/api/audio/stop', {});
  answerSpeech({ ...rtc.speech }); await cancelled;
  answerStatus({ ...rtc.audio, playing: 'greet', mouth: true, state: 'playing' }); await polling;
  assert.equal(backend.audioStatus().playing, null);
  assert.deepEqual(rtc.calls, [['robot.audio', { op: 'stop' }]]);
});

test('power turns off native speech and stops managed audio before requesting a board reboot', async () => {
  const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc);
  rtc.audio = { accepted: true, available: true, mouth_audio: true, stop_supported: true, playing: 'greet', mouth: true, state: 'playing' };
  rtc.speech.enabled = true;
  await backend.initialize(); rtc.calls = [];
  await backend.request('POST', '/api/system/power', { action: 'reboot' });
  assert.deepEqual(rtc.calls, [['robot.speech', { enabled: false }], ['robot.audio', { op: 'stop' }], ['robot.stop', {}], ['system.reboot', {}]]);
  assert.equal(rtc.speech.enabled, false);
});

test('missing optional feature methods are shown unsupported; other errors still fail connection', async () => {
  const rtc = new FakeRTC(); const original = rtc.rpc.bind(rtc);
  rtc.rpc = async (method, params) => {
    if (['robot.speech', 'robot.vision'].includes(method)) throw Object.assign(new Error('not found'), { code: -32601 });
    return original(method, params);
  };
  const backend = new DuckWebBackend(rtc);
  const status = await backend.initialize();
  assert.equal(status.capabilities.voice, false); assert.equal(status.voice.enabled, false);
  assert.match(status.voice.reason, /未提供/);
  rtc.rpc = async () => { throw Object.assign(new Error('permission'), { code: 14 }); };
  await assert.rejects(backend.initialize(), error => error.code === 14);
});

test('invalid ranges and nonexistent actions cannot reach robot RPC', async () => {
  const rtc = new FakeRTC(); const backend = new DuckWebBackend(rtc);
  for (const body of [{ kind: 'manual', vx: NaN }, { kind: 'manual', vx: .400001 }, { kind: 'manual', vy: .31 }, { kind: 'mouth', open: 2 },
    { kind: 'head', head: { raw_servo: 15 } }, { kind: 'action', action: 'custom-model' }]) {
    await assert.rejects(backend.control(body));
  }
  assert.deepEqual(rtc.calls, []);
});

test('a delayed speech query cannot emit a stale nonzero move after stop, release or cancellation', async () => {
  for (const operation of ['stop', 'release', 'cancel', 'close']) {
    const rtc = new FakeRTC(); const backend = new DuckWebBackend(rtc);
    const original = rtc.rpc.bind(rtc); let answerSpeech;
    rtc.rpc = (method, params) => method === 'robot.speech' ? new Promise(resolve => { answerSpeech = resolve; }) : original(method, params);
    const moving = backend.control({ kind: 'manual', vx: .2 }, { fromPhoneVoice: true });
    const rejection = assert.rejects(moving, /取消或过期/);
    if (operation === 'cancel') backend.cancelManual();
    else if (operation === 'close') backend.close();
    else await backend.control({ kind: operation });
    answerSpeech({ accepted: true, available: true, enabled: false, state: 'off' });
    await rejection;
    assert.equal(rtc.calls.some(([method, params]) => method === 'robot.move' && params.vx !== 0), false);
  }
});

test('a slow speech query expires the phone voice command without replay', async () => {
  const rtc = new FakeRTC(); const backend = new DuckWebBackend(rtc);
  rtc.rpc = async () => {
    await new Promise(resolve => setTimeout(resolve, 270));
    return { accepted: true, available: true, enabled: false, state: 'off' };
  };
  await assert.rejects(backend.control({ kind: 'manual', vx: .2 }, { fromPhoneVoice: true }), /取消或过期/);
});

test('a late move acknowledgement cannot restore local nonzero state after release', async () => {
  const rtc = new FakeRTC(); const backend = new DuckWebBackend(rtc);
  backend.setVoice(rtc.speech);
  const original = rtc.rpc.bind(rtc); let acknowledge;
  rtc.rpc = (method, params) => {
    if (method === 'robot.move' && params.vx !== 0) return new Promise(resolve => { acknowledge = resolve; });
    return original(method, params);
  };
  const movement = backend.control({ kind: 'manual', vx: .2 });
  await new Promise(resolve => setImmediate(resolve));
  await backend.control({ kind: 'release' });
  acknowledge({ accepted: true }); await movement;
  assert.deepEqual(backend.status().control.velocity, [0, 0, 0]);
  assert.equal(backend.status().control.manual_active, false);
});

test('a voice change cancels an older move query and old status queries cannot overwrite it', async () => {
  const rtc = new FakeRTC(); const backend = new DuckWebBackend(rtc);
  await backend.initialize();
  const original = rtc.rpc.bind(rtc); const answers = [];
  rtc.rpc = (method, params) => {
    if (method === 'robot.speech' && params.enabled === undefined) return new Promise(resolve => answers.push(resolve));
    return original(method, params);
  };
  const polling = backend.refreshStatus();
  const moving = backend.control({ kind: 'manual', vx: .2 }, { fromPhoneVoice: true });
  const cancelled = assert.rejects(moving, /取消或过期/);
  await backend.request('POST', '/api/voice', { enabled: true });
  for (const answer of answers) answer({ accepted: true, available: true, enabled: false, state: 'off' });
  await polling; await cancelled;
  assert.equal(backend.voice.enabled, true);
  assert.equal(rtc.calls.some(([method, params]) => method === 'robot.move' && params.vx !== 0), false);
});

// All posture tests use fake telemetry; no network or physical robot is involved.
function postureFixture(policy = 'stand', { frames = true } = {}) {
  const rtc = new FakeRTC(), original = rtc.rpc.bind(rtc);
  const fixture = { rtc, policy, t: 0, models: { accepted: true, walk: 'walk.onnx', stand: 'stand.onnx', sitstand: 'sit.onnx' },
    health: { healthy: true, imu: { ready: true }, torque_off: false }, pending: [] };
  const publish = () => rtc.notify('robot.state', { t: ++fixture.t, policy: fixture.policy,
    move: { applied: [0, 0, 0] }, safety: { fallen: false, limp: false } });
  const timer = frames ? setInterval(publish, 20) : null;
  fixture.close = () => { clearInterval(timer); for (const pending of fixture.pending) clearTimeout(pending); };
  fixture.publish = publish;
  rtc.rpc = async (name, params) => {
    const value = await original(name, params);
    if (name === 'robot.health') return fixture.health;
    if (name === 'robot.subscribe') return fixture.models;
    if (name === 'robot.do' && params.skill === 'sit_toggle') {
      fixture.policy = fixture.policy === 'sit' ? 'rise' : 'sit';
      if (fixture.policy === 'rise') fixture.pending.push(setTimeout(() => { fixture.policy = 'stand'; }, 100));
    }
    if (name === 'robot.enable') {
      fixture.policy = 'standup';
      fixture.pending.push(setTimeout(() => { fixture.policy = 'stand'; }, 100));
    }
    return value;
  };
  return fixture;
}

test('manual forward speed accepts requested +/-0.4 while lateral and turn ranges stay unchanged', async () => {
  const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc);
  backend.setVoice(rtc.speech);
  await backend.control({ kind: 'manual', vx: .4 });
  await backend.control({ kind: 'manual', vx: -.4 });
  assert.deepEqual(rtc.calls.filter(([name]) => name === 'robot.move').map(([, p]) => p.vx), [.4, -.4]);
  for (const body of [{ vx: -.40001 }, { vy: .30001 }, { vyaw: 1.50001 }]) {
    const before = rtc.calls.length;
    await assert.rejects(backend.control({ kind: 'manual', ...body }), /超出/);
    assert.equal(rtc.calls.length, before);
  }
});

test('init protection errors propagate without enable fallback or retry; cancellation stops a pending init', async () => {
  const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc), original = rtc.rpc.bind(rtc);
  rtc.rpc = async (name, params) => { const value = await original(name, params);
    return name === 'robot.init' ? { accepted: false, reason: 'safety protection latched' } : value; };
  await assert.rejects(backend.control({ kind: 'init' }), /safety protection latched/);
  assert.deepEqual(rtc.calls, [['robot.stop', {}], ['robot.init', {}]]);
  let finish;
  rtc.rpc = (name, params) => name === 'robot.stop' ? new Promise(resolve => { finish = resolve; }) : original(name, params);
  const pending = backend.control({ kind: 'init' });
  const rejected = assert.rejects(pending, /初始化已取消/);
  backend.cancelManual(); finish({ accepted: true }); await rejected;
  assert.equal(rtc.calls.filter(([name]) => name === 'robot.init').length, 1);
});

test('target posture is idempotent and confirms fresh sit/rise telemetry after exactly one toggle', async () => {
  const fixture = postureFixture('stand'), backend = new DuckWebBackend(fixture.rtc);
  try {
    assert.equal((await backend.setPosture('stand')).unchanged, true);
    assert.equal(fixture.rtc.calls.some(([name]) => name === 'robot.do'), false);
    const sit = await backend.control({ kind: 'posture', target: 'sit' });
    assert.equal(sit.posture.confirmed, true); assert.equal(sit.posture.policy, 'sit');
    assert.equal((await backend.setPosture('sit')).unchanged, true);
    assert.equal(fixture.rtc.calls.filter(([name]) => name === 'robot.do').length, 1);
    const stand = await backend.setPosture('stand');
    assert.equal(stand.confirmed, true); assert.equal(stand.policy, 'stand');
    assert.deepEqual(fixture.rtc.calls.filter(([name]) => name === 'robot.do'), [
      ['robot.do', { skill: 'sit_toggle' }], ['robot.do', { skill: 'sit_toggle' }]
    ]);
    assert.equal(fixture.rtc.calls.some(([name]) => ['robot.init', 'robot.enable'].includes(name)), false);
    assert.equal(fixture.rtc.listeners.size, 1, 'Temporary posture listener must be removed');
  } finally { fixture.close(); backend.close(); }
});

test('known nonseated states use standup and an already rising duck is awaited without retriggering', async () => {
  for (const initial of ['held', 'rise', 'standup']) {
    const fixture = postureFixture(initial), backend = new DuckWebBackend(fixture.rtc);
    if (initial !== 'held') fixture.pending.push(setTimeout(() => { fixture.policy = 'stand'; }, 150));
    try {
      assert.equal((await backend.setPosture('stand')).confirmed, true);
      assert.equal(fixture.rtc.calls.filter(([name]) => name === 'robot.enable').length, initial === 'held' ? 1 : 0);
      assert.equal(fixture.rtc.calls.some(([name]) => name === 'robot.do'), false);
    } finally { fixture.close(); backend.close(); }
  }
});

test('unknown, unsafe, missing model and busy postures cannot cause a blind toggle', async () => {
  for (const problem of ['unknown', 'limp', 'torque', 'model', 'none', 'busy']) {
    const fixture = postureFixture(problem === 'unknown' ? 'invented' : problem === 'busy' ? 'ground_pick' : 'stand');
    if (problem === 'limp') fixture.health = { ...fixture.health, healthy: false };
    if (problem === 'torque') fixture.health.torque_off = true;
    if (problem === 'model') fixture.models.sitstand = null;
    if (problem === 'none') fixture.models.sitstand = 'None';
    const backend = new DuckWebBackend(fixture.rtc);
    try {
      await assert.rejects(backend.setPosture('sit'));
      assert.equal(fixture.rtc.calls.some(([name]) => ['robot.do', 'robot.enable', 'robot.init'].includes(name)), false);
    } finally { fixture.close(); backend.close(); }
  }
});

test('stale telemetry and a posture changed during stop are rejected without toggling', async () => {
  const stale = postureFixture('stand', { frames: false }), backend = new DuckWebBackend(stale.rtc);
  backend.notification('robot.state', { t: 50, policy: 'stand' });
  const pending = backend.setPosture('sit');
  stale.rtc.notify('robot.state', { t: 50, policy: 'stand' });
  await assert.rejects(pending, /无法确认最新姿态/);
  assert.equal(stale.rtc.calls.some(([name]) => name === 'robot.do'), false);
  stale.close(); backend.close();
  const changed = postureFixture('stand'), b = new DuckWebBackend(changed.rtc), original = changed.rtc.rpc.bind(changed.rtc);
  changed.rtc.rpc = async (name, params) => { const value = await original(name, params); if (name === 'robot.stop') changed.policy = 'sit'; return value; };
  try {
    await assert.rejects(b.setPosture('sit'), /姿态已变化/);
    assert.equal(changed.rtc.calls.some(([name]) => name === 'robot.do'), false);
  } finally { changed.close(); b.close(); }
});

test('stop, relax, disposal and caller cancellation prevent a pending posture submission', async () => {
  for (const cancel of ['stop', 'relax', 'close', 'caller']) {
    const fixture = postureFixture('stand'), backend = new DuckWebBackend(fixture.rtc), original = fixture.rtc.rpc.bind(fixture.rtc);
    let finish, current = true;
    fixture.rtc.rpc = (name, params) => name === 'robot.health' ? new Promise(resolve => { finish = resolve; }) : original(name, params);
    const pending = backend.setPosture('sit', { current: () => current });
    const rejected = assert.rejects(pending, error => error.code === 'CANCELLED');
    while (!finish) await new Promise(resolve => setImmediate(resolve));
    if (cancel === 'close') backend.close();
    else if (cancel === 'caller') current = false;
    else await backend.control({ kind: cancel });
    finish(fixture.health); await rejected;
    assert.equal(fixture.rtc.calls.some(([name]) => ['robot.do', 'robot.enable', 'robot.init'].includes(name)), false);
    fixture.close(); backend.close();
  }
});

test('standup telemetry observed before its acknowledgement still confirms the target once', async () => {
  const fixture = postureFixture('held'), backend = new DuckWebBackend(fixture.rtc), original = fixture.rtc.rpc.bind(fixture.rtc);
  fixture.rtc.rpc = async (name, params) => { const value = await original(name, params);
    if (name === 'robot.enable') await new Promise(resolve => setTimeout(resolve, 180)); return value; };
  try {
    assert.equal((await backend.setPosture('stand')).confirmed, true);
    assert.equal(fixture.rtc.calls.filter(([name]) => name === 'robot.enable').length, 1);
  } finally { fixture.close(); backend.close(); }
});

test('model availability treats the real none sentinel and empty paths as absent', () => {
  const backend = new DuckWebBackend(new FakeRTC());
  for (const unavailable of ['none', 'NONE', ' None ', '', '  ', null, undefined]) {
    backend.models.kick_left = unavailable;
    assert.equal(backend.modelStatus().slots.kick_left.path, null);
  }
  backend.models.kick_left = '/opt/robot/none.onnx';
  assert.equal(backend.modelStatus().slots.kick_left.path, '/opt/robot/none.onnx');
  backend.close();
});

test('cancelling an old command prevents delayed mouth/audio writes without stopping audio already playing', async () => {
  for (const kind of ['mouth', 'audio']) {
    const rtc = new FakeRTC(), backend = new DuckWebBackend(rtc), original = rtc.rpc.bind(rtc);
    rtc.audio = { accepted: true, available: true, mouth_audio: true, stop_supported: true, playing: 'laugh', mouth: false, state: 'playing' };
    await backend.initialize(); rtc.calls = [];
    let answer;
    rtc.rpc = (method, params) => (kind === 'mouth' ? method === 'robot.audio' && params.op === 'status' : method === 'robot.speech')
      ? new Promise(resolve => { answer = resolve; }) : original(method, params);
    const pending = kind === 'mouth' ? backend.control({ kind: 'mouth', open: 1 })
      : backend.request('POST', '/api/audio/play', { tag: 'greet', mouth: false });
    const rejected = assert.rejects(pending, /取消/);
    if (kind === 'mouth') backend.cancelMouth(); else backend.cancelPendingAudio();
    assert.equal(backend.audioStatus().playing.tag, 'laugh', 'Cancelling a queued request must not stop an existing sound');
    answer(kind === 'mouth' ? { ...rtc.audio } : { ...rtc.speech }); await rejected;
    assert.equal(rtc.calls.some(([method, params]) => method === 'robot.mouth' || method === 'robot.sound'
      || method === 'robot.audio' && ['play', 'stop'].includes(params.op)), false);
    backend.close();
  }
});


function audioLibraryFixture() {
  const rtc = new FakeRTC(), calls = [];
  rtc.audio = { accepted: true, available: true, mouth_audio: true, stop_supported: true,
    file_audio: true, builtin_overrides: true, playing: null, mouth: false, state: 'idle' };
  const library = { uploads: true, items: [{ id: 'a'.repeat(24), name: 'hello.wav', bytes: 48044, duration_s: 1 }],
    overrides: { greet: { id: 'b'.repeat(24), name: 'welcome.wav', bytes: 48044, duration_s: 1 } } };
  const backend = new DuckWebBackend(rtc, async (method, path) => {
    calls.push([method, path]);
    if (method === 'DELETE') {
      if (path.includes('/overrides/')) delete library.overrides[path.split('/').at(-1)];
      else library.items = library.items.filter(item => item.id !== path.split('/').at(-1));
      return { ok: true };
    }
    return structuredClone(library);
  });
  return { rtc, backend, calls, library };
}

test('audio library discovery uses read-only HTTP once, polling stays on RTC, and explicit refresh updates metadata', async () => {
  const { rtc, backend, calls, library } = audioLibraryFixture();
  const initial = await backend.initialize();
  assert.equal(initial.audio.uploads, true); assert.equal(initial.audio.builtin_overrides, true);
  assert.equal(initial.audio.overrides.greet.name, 'welcome.wav');
  assert.deepEqual(calls, [['GET', '/api/audio']]);
  await backend.refreshStatus(); await backend.refreshStatus();
  assert.equal(calls.length, 1, 'one-second telemetry polling must not fetch the library');
  library.items[0].name = 'replacement.wav';
  assert.equal((await backend.request('GET', '/api/audio')).items[0].name, 'replacement.wav');
  assert.equal(calls.length, 2);
  assert.equal(rtc.calls.some(([name, params]) => name === 'robot.audio' && params.op !== 'status'), false);
});

test('custom playback maps stable ID to file_id, builtin overrides keep tag semantics, and sound-only never powers mouth', async () => {
  const { rtc, backend, library } = audioLibraryFixture(); await backend.initialize(); rtc.calls = [];
  const result = await backend.request('POST', '/api/audio/play', { id: library.items[0].id, mouth: false });
  assert.deepEqual(rtc.calls, [['robot.speech', {}], ['robot.audio', { op: 'play', file_id: library.items[0].id, mouth: false }]]);
  assert.equal(result.audio.playing.name, 'hello.wav');
  await backend.request('POST', '/api/audio/play', { tag: 'greet', mouth: false });
  assert.equal(backend.audioStatus().playing.name, 'welcome.wav');
  assert.equal(rtc.calls.some(([name]) => name === 'robot.mouth' || name === 'robot.enable'), false);
  const before = rtc.calls.length;
  for (const body of [{ id: '../bad' }, { id: library.items[0].id, tag: 'greet' }]) {
    await assert.rejects(backend.request('POST', '/api/audio/play', body), /有效文件/);
  }
  assert.equal(rtc.calls.length, before);
});

test('library delete and restore use only explicit allowed HTTP paths then reload catalog', async () => {
  const { rtc, backend, calls, library } = audioLibraryFixture(); await backend.initialize(); rtc.calls = []; calls.length = 0;
  await backend.request('DELETE', '/api/audio/overrides/greet');
  assert.deepEqual(backend.audioStatus().overrides, {});
  await backend.request('DELETE', `/api/audio/${library.items[0].id}`);
  assert.deepEqual(backend.audioStatus().items, []);
  assert.deepEqual(calls.map(call => call[0]), ['DELETE', 'GET', 'DELETE', 'GET']);
  assert.deepEqual(rtc.calls, []);
  for (const path of ['/api/audio/overrides/nope', '/api/audio/../../models', '/api/audio/unknown']) {
    await assert.rejects(backend.request('DELETE', path), /目标无效/);
  }
  assert.equal(calls.length, 4);
});

test('old mediad and mixed old robotd disable file management accurately while builtins still play', async () => {
  const rtc = new FakeRTC();
  const backend = new DuckWebBackend(rtc, async () => ({ supported: false, error: '请更新板端 mediad' }));
  const status = await backend.initialize();
  assert.equal(status.audio.uploads, false); assert.match(status.audio.library_reason, /更新板端 mediad/);
  await backend.request('POST', '/api/audio/play', { tag: 'greet', mouth: false });
  assert.ok(rtc.calls.some(([name]) => name === 'robot.sound'));
  await assert.rejects(backend.request('POST', '/api/audio/play', { id: 'a'.repeat(24) }), /更新板端/);
  const mixed = audioLibraryFixture(); delete mixed.rtc.audio.file_audio;
  await mixed.backend.initialize();
  assert.equal(mixed.backend.audioStatus().uploads, false);
  await assert.rejects(mixed.backend.request('DELETE', '/api/audio/overrides/greet'), /更新板端/);
  await assert.rejects(mixed.backend.request('POST', '/api/audio/play', { tag: 'greet' }), /更新板端/);
  await mixed.backend.request('POST', '/api/audio/play', { tag: 'alarm' });
});

test('library outage never breaks control connection, refresh recovers, and closed sessions discard late catalogs', async () => {
  const { backend } = audioLibraryFixture();
  const transport = backend.audioLibraryRequest;
  backend.audioLibraryRequest = async () => { throw new Error('音频库连接超时，请刷新重试'); };
  assert.equal((await backend.initialize()).audio.uploads, false);
  assert.match(backend.audioStatus().library_reason, /超时/);
  backend.audioLibraryRequest = transport;
  assert.equal((await backend.request('GET', '/api/audio')).uploads, true);
  let finish;
  backend.audioLibraryRequest = () => new Promise(resolve => { finish = resolve; });
  const pending = backend.refreshAudioLibrary();
  backend.close();
  finish({ uploads: true, items: [{ id: 'late', name: 'wrong duck' }], overrides: {} }); await pending;
  assert.equal(backend.audioStatus().items[0].name, 'hello.wav');
});

test('touch uses the confirmed switch, with no speech RPC on first push, hold, polling or release', async t => {
  let now = 0;
  t.mock.method(performance, 'now', () => now);
  const rtc = new FakeRTC(), b = new DuckWebBackend(rtc);
  const sample = vx => b.control({ kind: 'manual', vx });
  await assert.rejects(sample(.1), /尚未确认/);
  assert.deepEqual(rtc.calls, []);
  await b.initialize();
  rtc.calls = [];
  for (now = 0; now < 5000; now += 100) {
    await sample(now < 1000 ? .1 : -.1);
    if (now % 2000 === 0) await b.refreshStatus();
  }
  await b.control({ kind: 'release' });
  assert.equal(rtc.calls.filter(([m]) => m === 'robot.speech').length, 0);
  assert.equal(rtc.calls.filter(([m]) => m === 'robot.health').length, 3);
  const speeds = rtc.calls.filter(([m]) => m === 'robot.move').map(([, p]) => p.vx);
  assert.deepEqual(speeds, [...Array(10).fill(.1), ...Array(40).fill(-.1), 0]);
  assert.equal(b.joystick, null);
  rtc.speech.enabled = true;
  await b.refreshStatus();
  await assert.rejects(sample(.2), /语音/);
  await b.request('POST', '/api/voice', { enabled: false });
  rtc.calls = [];
  await sample(.2);
  assert.deepEqual(rtc.calls.map(([m]) => m), ['robot.move']);
});

test('a prolonged movement gap still disarms the gesture', async t => {
  let now = 0;
  t.mock.method(performance, 'now', () => now);
  const rtc = new FakeRTC(), b = new DuckWebBackend(rtc);
  b.setVoice(rtc.speech);
  await b.control({ kind: 'manual', vx: .2 });
  now = 510;
  assert.match(b.joystickIssue(), /延迟/);
  await assert.rejects(b.control({ kind: 'manual', vx: .3 }), /延迟/);
  await b.control({kind: 'release'});
  assert.deepEqual(rtc.calls.map(([, p]) => p.vx), [.2, 0]);
});

test('release bypasses outstanding move acknowledgements and backpressure', async () => {
  const { ManualSender } = require('../duck-core.js');
  const rtc = new FakeRTC(), b = new DuckWebBackend(rtc), moves = [], errors = [], replies = [];
  rtc.dc = { ordered: true, bufferedAmount: 0 };
  b.setVoice(rtc.speech);
  rtc.rpc = async (method, p) => {
    assert.equal(method, 'robot.move');
    moves.push(p.vx);
    if (p.vx) return new Promise(resolve => replies.push(resolve));
    return { accepted: true };
  };
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const sender = new ManualSender(body => b.control(body), e => errors.push(e),
    () => { b.cancelManual(); return true; }, () => b.joystickWindow());
  sender.allowed = true;
  const push = async vx => { sender.set({ vx }); sender.tick(); await flush(); };
  await push(-.2); await push(.1); await push(.2); await push(.3);
  assert.deepEqual(moves, [-.2, .1, .2]);
  rtc.dc.bufferedAmount = 100;
  sender.reset(); await flush();
  assert.deepEqual(moves, [-.2, .1, .2, 0]);
  for (const resolve of replies.reverse()) resolve({ accepted: true });
  await flush();
  assert.equal(b.status().control.manual_active, false);
  assert.deepEqual(errors, []);
});

test('only explicit ESP32 no-speech capability uses the larger send window', async () => {
  const rtc = new FakeRTC(), b = new DuckWebBackend(rtc);
  rtc.speech = { available: false, enabled: false, state: 'unavailable' };
  await b.initialize();
  b.info.serial = 'AABBCCDDEEFF';
  assert.equal(b.directJoystick, false);
  b.models.roller = 'rollerswalk_v1.0';
  assert.equal(b.directJoystick, true);
  rtc.calls = [];
  await b.control({ kind: 'manual', vx: .2 });
  assert.deepEqual(rtc.calls.map(([method]) => method), ['robot.move']);
  b.setVoice({ ...rtc.speech, accepted: false });
  assert.equal(b.directJoystick, false);
  rtc.speech = { available: true, enabled: true, state: 'on' };
  await b.control({ kind: 'release' });
  await b.refreshStatus();
  rtc.calls = [];
  assert.equal(b.directJoystick, false);
  await assert.rejects(b.control({ kind: 'manual', vx: .2 }), /不支持语音/);
  assert.deepEqual(rtc.calls, []);
});

test('ESP32 delayed reply batch ignores expired moves and counts only fresh accepted commands', async t => {
  let now = 0;
  t.mock.method(performance, 'now', () => now);
  const rtc = new FakeRTC(), b = new DuckWebBackend(rtc), replies = [];
  b.info.serial = 'AABBCCDDEEFF';
  b.models.roller = 'rollerse_v1.0';
  b.setVoice({ available: false, enabled: false, state: 'unavailable' });
  rtc.rpc = () => new Promise(resolve => replies.push(resolve));
  const old = b.control({kind: 'manual', vx: .2});
  now = 300;
  const recent = b.control({kind: 'manual', vx: -.1});
  now = 520;
  replies[0]({accepted: true});
  assert.equal((await old).skipped, true);
  assert.match(b.joystickIssue(), /确认已中断/);
  replies[1]({accepted: true}); await recent;
  assert.equal(b.joystickIssue(), '');
  assert.equal(b.status().control.velocity[0], -.1);
  now = 650;
  const malformed = b.control({kind: 'manual', vx: .2});
  replies[2]({});
  await assert.rejects(malformed, /未确认/);
  assert.equal(b.joystick.lastAck, 520);
});

test('ESP32 sends latest values with bounded replies and immediate release even under backpressure', async () => {
  const { ManualSender } = require('../duck-core.js');
  const rtc = new FakeRTC(), b = new DuckWebBackend(rtc);
  rtc.dc = { ordered: true, bufferedAmount: 0 };
  b.info.serial = '000000000000';
  b.models.roller = null;
  b.setVoice({ available: false, enabled: false, state: 'unavailable' });
  const sent = [], replies = [], errors = [];
  rtc.rpc = (method, params) => {
    assert.equal(method, 'robot.move');
    sent.push(params.vx);
    return params.vx ? new Promise((resolve, reject) => replies.push({ resolve, reject })) : Promise.resolve({ accepted: true });
  };
  const sender = new ManualSender(body => b.control(body), e => errors.push(e),
    () => { b.cancelManual(); return true; }, () => b.joystickWindow());
  sender.allowed = true;
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const tick = async vx => { sender.set({ vx, vy: 0, vyaw: 0 }); sender.tick(); await flush(); };
  for (const vx of [.1, .2, .3, .4, .15]) await tick(vx);
  assert.deepEqual(sent, [.1, .2, .3, .4]);
  replies[2].resolve({ accepted: true }); await flush();
  replies[0].resolve({ accepted: true }); await flush();
  assert.equal(b.status().control.velocity[0], .3);
  rtc.dc.bufferedAmount = 100;
  await tick(.25);
  rtc.dc.bufferedAmount = 0;
  await tick(-.2);
  assert.deepEqual(sent, [.1, .2, .3, .4, -.2]);
  rtc.dc.bufferedAmount = 100;
  sender.reset(); await flush();
  assert.equal(sent.at(-1), 0);
  assert.equal(sender.pending, null, 'confirmed release frees the next gesture even if old replies never arrive');
  replies[1].reject(new Error('old request'));
  replies[3].resolve({ accepted: true });
  replies[4].resolve({ accepted: true });
  await flush();
  assert.equal(sender.pending, null);
  assert.deepEqual(errors, []);
  assert.equal(b.status().control.manual_active, false);
  assert.deepEqual(b.status().control.velocity, [0, 0, 0]);
});
