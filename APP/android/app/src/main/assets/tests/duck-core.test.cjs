'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const C = require('../duck-core.js');
const flush = () => new Promise(resolve => setImmediate(resolve));

test('system status labels require confirmed torque-off and translate known policy values', () => {
  assert.equal(C.policyLabel({ policy: 'held', safety: { limp: true } }, {}), '待命');
  assert.equal(C.policyLabel({ policy: 'stand', safety: { limp: true } }, { torque_off: false }), '站立');
  assert.equal(C.policyLabel({ policy: 'held' }, { torque_off: true }), '已卸力');
  assert.equal(C.policyLabel({ policy: 'held' }, { torque_off: 'true' }), '待命');
  assert.equal(C.policyLabel({ policy: 'sit' }, {}), '坐姿');
  assert.equal(C.policyLabel({ policy: 'handstand_setup' }, {}), '等待翻转');
  assert.equal(C.policyLabel({ policy: 'handstand' }, {}), '倒立中');
  assert.equal(C.policyLabel({ policy: 'hop_stable' }, {}), '跳跃中');
  assert.equal(C.policyLabel({ policy: 'motion_hold' }, {}), '动作已停，待扶正');
  assert.equal(C.policyLabel({ policy: 'disabled' }, {}), '未启用');
  assert.equal(C.policyLabel({ policy: 'limp' }, {}), '状态未知');
  assert.equal(C.policyLabel({ policy: 'future_mode' }, {}), '状态未知');
  assert.equal(C.policyLabel({ policy: 'toString' }, {}), '状态未知');
  assert.equal(C.policyLabel(null, null), '状态未知');
});

test('duck Wi-Fi keeps measured dBm and NetworkManager percent independent of BLE RSSI', () => {
  const connected = { state: 'connected' };
  assert.equal(C.wifiSignal({ ...connected, rssi_dbm: -61, signal: 73 }), '-61 dBm · 73%');
  assert.equal(C.wifiSignal({ ...connected, signal: 0 }), '0%');
  assert.equal(C.wifiSignal({ ...connected, signal: 100, rssi_dbm: null }), '100%');
  assert.equal(C.wifiSignal({ ...connected, rssi_dbm: -85, signal: null }), '-85 dBm');
  assert.equal(C.wifiSignal({ ...connected, rssi: -43 }), '—');
  for (const state of ['connecting', 'disconnected', 'unavailable', undefined]) {
    assert.equal(C.wifiSignal({ state, rssi_dbm: -44, signal: 90 }), '—');
  }
  for (const [signal, rssi_dbm] of [[null, null], [-1, -127], [101, 0], ['90', '-43'], [NaN, Infinity]]) {
    assert.equal(C.wifiSignal({ ...connected, rssi_dbm, signal }), '—');
  }
});

test('BLE results deduplicate by address and freeze in descending RSSI order', () => {
  const source = [
    { address: 'b', name: '鸭乙', rssi: -70 },
    { address: 'a', name: '鸭甲', rssi: -55 },
    { address: 'b', name: '鸭乙改名', rssi: -40 },
    { address: 'c' }, null, { name: 'missing-address' }
  ];
  const result = C.rankDevices(source);
  assert.deepEqual(result.map(d => d.address), ['b', 'a', 'c']);
  assert.equal(result[0].name, '鸭乙改名');
  assert.equal(result[2].rssi, -127);
  source[2].rssi = -99;
  assert.equal(result[0].rssi, -40);
});

test('the live BLE link is separate from advertising results and expires on disconnect', () => {
  const active = { address: 'C4:9E:7E:FB:2C:A6', name: 'DUCK-FB2CA4' };
  const other = { address: 'C4:9E:7E:FB:2C:8A', name: 'DUCK-FB2C88', rssi: -40 };
  const nearby = [other];
  assert.deepEqual(C.rankDevices(nearby, active), [{ ...active, connected: true }, other]);
  assert.deepEqual(C.rankDevices([], active), [{ ...active, connected: true }]);
  assert.deepEqual(C.rankDevices([...nearby, { ...active, name: 'old', rssi: -30 }], active),
    [{ ...active, connected: true }, other]);
  assert.deepEqual(C.rankDevices(nearby, null), [other]);
  assert.deepEqual(C.rankDevices([], null), []);
});

test('saved layout rejects unknown actions and repairs duplicate/incomplete order', () => {
  const result = C.settings({ actionOrder: ['roulade', 'bad', 'roulade'], hiddenActions: ['bad', 'kick_left', 'kick_left'], actionsPerPage: -1 });
  assert.equal(result.actionOrder[0], 'roulade');
  assert.equal(result.actionOrder.length, 7);
  assert.equal(new Set(result.actionOrder).size, 7);
  assert.deepEqual(result.actionOrder.slice(-2), ['handstand', 'hop_stable']);
  assert.deepEqual(result.hiddenActions, ['kick_left']);
  assert.equal(result.actionsPerPage, 4);
  assert.equal(C.settings(null).actionOrder.length, 7);
  assert.equal(Object.hasOwn(C.SLOTS, 'handstand'), false);
  assert.equal(Object.hasOwn(C.SLOTS, 'hop_stable'), false);
  assert.equal(C.settings(null).connectionMode, 'web');
  assert.equal(C.settings({ connectionMode: 'service' }).connectionMode, 'service');
  assert.equal(C.settings({ connectionMode: 'invalid' }).connectionMode, 'web');
});

test('joystick coordinates have a dead zone and bounded circular range', () => {
  const box = { left: 10, top: 20, width: 100, height: 100 };
  assert.deepEqual(C.padPoint(60, 70, box), { x: 0, y: 0 });
  const point = C.padPoint(10000, -10000, box);
  assert.ok(Math.abs(Math.hypot(point.x, point.y) - 1) < 1e-12);
  assert.deepEqual(C.velocity({ x: -1, y: -1 }, { x: 1, y: 0 }), { vx: .1, vy: .1, vyaw: -.1 });
});

test('old or malformed saved speeds use the new slow defaults; valid speeds survive loading', () => {
  assert.equal(C.settings({}).linearSpeed, .1);
  assert.equal(C.settings({}).turnSpeed, .1);
  for (const value of [undefined, null, '0.3', NaN, Infinity, -1, 0, .009, 99]) {
    const settings = C.settings({ linearSpeed: value, turnSpeed: value });
    assert.equal(settings.linearSpeed, .1); assert.equal(settings.turnSpeed, .1);
  }
  const settings = C.settings({ linearSpeed: .07, turnSpeed: .2 });
  assert.equal(settings.linearSpeed, .07); assert.equal(settings.turnSpeed, .2);
  assert.equal(C.settings({ linearSpeed: .3 }).linearSpeed, .3);
  assert.equal(C.settings({ turnSpeed: 1.5 }).turnSpeed, 1.5);
  assert.equal(C.settings({ linearSpeed: .31, turnSpeed: 1.51 }).linearSpeed, .1);
  assert.equal(C.settings({ linearSpeed: .31, turnSpeed: 1.51 }).turnSpeed, .1);
});

test('joystick output uses configured speeds with circular translation and proportional turn', () => {
  const limits = C.settings({ linearSpeed: .07, turnSpeed: .2 });
  assert.deepEqual(C.velocity({ x: -1, y: -.5 }, { x: .5 }, limits), { vx: .035, vy: .07, vyaw: -.1 });
  const pad = C.padPoint(1000, -1000, { left: 0, top: 0, width: 100, height: 100 });
  const v = C.velocity(pad, { x: -1 }, limits);
  assert.ok(Math.abs(Math.hypot(v.vx, v.vy) - .07) < 1e-12);
  assert.equal(v.vyaw, .2);
  const stopped = C.velocity({ x: 0, y: 0 }, { x: 0 }, limits);
  assert.ok(!stopped.vx && !stopped.vy && !stopped.vyaw);
  assert.equal(C.velocity({ x: 1, y: -1 }, { x: 1 }, { linearSpeed: 9, turnSpeed: Infinity }).vx, .1);
});

test('manual sender never sends while disabled, bounds requests, and releases once', async () => {
  const calls = [];
  const sender = new C.ManualSender(async value => { calls.push(value); });
  sender.set({ vx: .1, vy: 0, vyaw: 0 }); sender.tick();
  await flush(); assert.equal(calls.length, 0);
  sender.allowed = true;
  sender.tick(); sender.tick(); await flush();
  assert.equal(calls.length, 1); assert.equal(calls[0].kind, 'manual');
  sender.set({ vx: 0, vy: 0, vyaw: 0 });
  sender.reset(); sender.reset(); await flush();
  assert.equal(calls.filter(call => call.kind === 'release').length, 1);
});

test('release is ordered after an in-flight move and cannot leave a stale move last', async () => {
  const calls = [];
  let resolveMove;
  const sender = new C.ManualSender(value => {
    calls.push(value.kind);
    if (value.kind === 'manual') return new Promise(resolve => { resolveMove = resolve; });
    return Promise.resolve();
  });
  sender.allowed = true;
  sender.set({ vx: .2, vy: 0, vyaw: 0 }); sender.tick(); await flush();
  sender.reset(); await flush(); assert.deepEqual(calls, ['manual']);
  resolveMove(); await flush();
  assert.deepEqual(calls, ['manual', 'release']);
});

test('voice stop suspends held sticks without automatically clearing the stop latch', async () => {
  const calls = [];
  const sender = new C.ManualSender(async value => { calls.push(value.kind); });
  sender.allowed = true;
  sender.set({ vx: .2, vy: 0, vyaw: 0 }); sender.tick(); await flush();
  sender.suspend(); sender.set({ vx: 0, vy: 0, vyaw: 0 }); sender.tick(); await flush();
  assert.deepEqual(calls, ['manual']);
  assert.equal(sender.allowed, false);
});

test('failed movement stops further heartbeats and reports the error', async () => {
  const errors = [];
  let calls = 0;
  const sender = new C.ManualSender(async () => { calls++; throw new Error('断线'); }, error => errors.push(error.message));
  sender.allowed = true;
  sender.set({ vx: .1, vy: 0, vyaw: 0 }); sender.tick(); await flush();
  sender.tick(); await flush();
  assert.equal(calls, 1); assert.equal(sender.allowed, false); assert.deepEqual(errors, ['断线']);
});

test('ready WebRTC control is preferred and receives one authenticated envelope', async () => {
  const calls = [];
  const body = { kind: 'manual', vx: .2, vy: 0, vyaw: 0 };
  const result = await C.coordinatedControl(body, {
    rtc: { isOpen: () => true, rpc: async (...args) => { calls.push(args); return { ok: true, control: {} }; } },
    envelope: async command => ({ token: 'one-request-only', command: { ...command, seq: 12 } }),
    http: async () => { throw new Error('HTTP must not be used'); }
  });
  assert.equal(result.ok, true);
  assert.deepEqual(calls, [['app.control', { token: 'one-request-only', command: { ...body, seq: 12 } }, 3000]]);
});

test('HTTP remains available before the WebRTC data channel is ready', async () => {
  const calls = [];
  const body = { kind: 'release' };
  await C.coordinatedControl(body, {
    rtc: { isOpen: () => false, rpc: async () => { throw new Error('RTC is not open'); } },
    envelope: async () => { throw new Error('No envelope should be generated'); },
    http: async value => { calls.push(value); return { ok: true }; }
  });
  assert.deepEqual(calls, [body]);
});

test('failed or timed-out WebRTC control is never replayed through HTTP', async () => {
  let fallbackCalls = 0;
  for (const error of [new Error('控制请求超时'), new Error('旧序号')]) {
    await assert.rejects(C.coordinatedControl({ kind: 'manual', vx: .2 }, {
      rtc: { isOpen: () => true, rpc: async () => { throw error; } },
      envelope: async command => ({ token: 'token', command }),
      http: async () => { fallbackCalls++; return { ok: true }; }
    }), error);
  }
  assert.equal(fallbackCalls, 0);
});

test('native foreground/authentication rejection cannot fall back around its guard', async () => {
  let calls = 0;
  await assert.rejects(C.coordinatedControl({ kind: 'manual' }, {
    rtc: { isOpen: () => true, rpc: async () => { calls++; } },
    envelope: async () => { throw new Error('控制已暂停'); },
    http: async () => { calls++; }
  }), /控制已暂停/);
  assert.equal(calls, 0);
});

class FakeSocket {
  constructor(url) { this.url = url; this.readyState = 1; this.sent = []; }
  send(text) { this.sent.push(JSON.parse(text)); }
  close() { this.readyState = 3; }
}
class FakePeer {
  constructor() { this.candidates = []; }
  async setRemoteDescription(value) { this.remote = value; }
  async createAnswer() { return { type: 'answer', sdp: 'local-answer' }; }
  async setLocalDescription(value) { this.local = value; }
  async addIceCandidate(value) { this.candidates.push(value); }
  close() { this.closed = true; }
}
function client() {
  const events = [];
  const rtc = new C.DuckRTC({ state: state => events.push(state), error: error => { throw error; }, track() {}, notification() {} }, { WebSocket: FakeSocket, RTCPeerConnection: FakePeer });
  rtc.connect('192.168.1.2');
  return { rtc, events };
}

test('WebRTC uses the actual producer-offer signalling handshake', async () => {
  const { rtc } = client();
  assert.equal(rtc.ws.url, 'ws://192.168.1.2:8443');
  await rtc.signal({ type: 'welcome', peerId: 'us' });
  await rtc.signal({ type: 'list', producers: [{ id: 'robot' }] });
  assert.deepEqual(rtc.ws.sent.slice(0, 2), [{ type: 'list' }, { type: 'startSession', peerId: 'robot' }]);
  await rtc.signal({ type: 'sessionStarted', sessionId: 'session-1' });
  await rtc.signal({ type: 'peer', sessionId: 'session-1', sdp: { type: 'offer', sdp: 'robot-offer' } });
  assert.deepEqual(rtc.pc.remote, { type: 'offer', sdp: 'robot-offer' });
  assert.deepEqual(rtc.ws.sent[2], { type: 'peer', sessionId: 'session-1', sdp: { type: 'answer', sdp: 'local-answer' } });
  await rtc.signal({ type: 'peer', sessionId: 'session-1', ice: { candidate: 'candidate-data', sdpMLineIndex: 0 } });
  assert.deepEqual(rtc.pc.candidates, [{ candidate: 'candidate-data', sdpMLineIndex: 0 }]);
  rtc.close();
});

test('WebRTC ignores peers from another session and reports an absent camera producer', async () => {
  const { rtc, events } = client();
  await rtc.signal({ type: 'list', producers: [] });
  assert.ok(events.some(event => event.includes('无视频源')));
  await rtc.signal({ type: 'sessionStarted', sessionId: 'session-1' });
  await rtc.signal({ type: 'peer', sessionId: 'old-session', sdp: { type: 'offer', sdp: 'wrong' } });
  assert.equal(rtc.pc.remote, undefined);
  rtc.close();
});

test('failed WebRTC immediately rejects pending work and cannot keep an open-looking data channel', async () => {
  const { rtc, events } = client();
  await rtc.signal({ type: 'sessionStarted', sessionId: 'failed-peer' });
  const pc = rtc.pc, sent = [];
  const waiting = assert.rejects(rtc.waitOpen(1000), /协商失败/);
  const dc = { readyState: 'open', send: value => sent.push(JSON.parse(value)) };
  pc.ondatachannel({ channel: dc });
  const pending = assert.rejects(rtc.rpc('robot.health'), /会话已结束/);
  let closes = 0;
  pc.close = () => { closes++; pc.connectionState = 'closed'; pc.onconnectionstatechange(); };
  pc.connectionState = 'failed'; pc.onconnectionstatechange();
  await pending; await waiting;
  assert.equal(closes, 1, 'close callback must not re-enter the discarded peer');
  assert.equal(rtc.pc, null); assert.equal(rtc.dc, null);
  assert.equal(rtc.isOpen(), false); assert.equal(rtc.pending.size, 0);
  assert.equal(events.at(-1), '视频连接失败');
  await assert.rejects(rtc.rpc('robot.move', { vx: .1 }), /未连接/);
  assert.deepEqual(sent.map(value => value.method), ['robot.health']);
  dc.onmessage({ data: JSON.stringify({ id: sent[0].id, result: { healthy: true } }) });
  assert.equal(rtc.pending.size, 0, 'late messages from the failed channel are ignored');
  rtc.close();
});

test('temporary WebRTC disconnect pauses RPCs and recovers the same peer when connected again', async () => {
  const { rtc } = client();
  await rtc.signal({ type: 'sessionStarted', sessionId: 'recover-peer' });
  const pc = rtc.pc, sent = [];
  const dc = { readyState: 'open', send: value => sent.push(JSON.parse(value)) };
  pc.ondatachannel({ channel: dc }); pc.connectionState = 'connected'; pc.onconnectionstatechange();
  assert.equal(rtc.isOpen(), true);
  pc.connectionState = 'disconnected'; pc.onconnectionstatechange();
  assert.equal(rtc.isOpen(), false);
  assert.equal(rtc.pc, pc); assert.equal(rtc.dc, dc); assert.equal(pc.closed, undefined);
  await assert.rejects(rtc.rpc('robot.move', { vx: .1 }), /未连接/);
  assert.deepEqual(sent, []);
  const recovered = rtc.waitOpen(1000);
  pc.connectionState = 'connected'; pc.onconnectionstatechange(); await recovered;
  assert.equal(rtc.isOpen(), true); assert.equal(rtc.pc, pc);
  const response = rtc.rpc('robot.health');
  dc.onmessage({ data: JSON.stringify({ id: sent[0].id, result: { healthy: true } }) });
  assert.deepEqual(await response, { healthy: true });
  pc.connectionState = 'closed'; assert.equal(rtc.isOpen(), false);
  rtc.close();
});

test('WebRTC explicitly allows existing web RPCs and refuses arbitrary motor/config operations', async () => {
  const { rtc } = client();
  const sent = [];
  rtc.dc = { readyState: 'open', send: value => sent.push(JSON.parse(value)) };
  for (const method of ['motor.write', 'net.connect', 'update.apply', 'system.exec']) {
    await assert.rejects(rtc.rpc(method), /白名单/);
  }
  assert.deepEqual(sent, []);
  for (const method of ['media.video', 'voice.chat', 'system.info', 'robot.subscribe', 'robot.health', 'robot.setMode', 'robot.speech', 'robot.vision', 'robot.move', 'robot.audio', 'system.reboot', 'system.restartRobot', 'robot.shutdown', 'update.status', 'update.check']) {
    const response = rtc.rpc(method);
    assert.equal(sent.at(-1).method, method);
    if (method === 'system.restartRobot') assert.deepEqual(sent.at(-1), { jsonrpc: '2.0', id: sent.at(-1).id, method, params: {} });
    const request = sent.at(-1);
    const waiting = rtc.pending.get(request.id); clearTimeout(waiting.timer); rtc.pending.delete(request.id); waiting.resolve({}); await response;
  }
  rtc.close();
});

test('manual cancellation can send zero immediately while old async work is pending', async () => {
  const calls = [];
  let resolveMove;
  let cancelled = 0;
  const sender = new C.ManualSender(value => {
    calls.push(value.kind);
    if (value.kind === 'manual') return new Promise(resolve => { resolveMove = resolve; });
    return Promise.resolve();
  }, () => { throw new Error('cancelled work should not report an error'); }, () => { cancelled++; return true; });
  sender.allowed = true;
  sender.set({ vx: .1, vy: 0, vyaw: 0 }); sender.tick(); await flush();
  sender.reset(); await flush();
  assert.deepEqual(calls, ['manual', 'release']);
  assert.ok(cancelled > 0);
  resolveMove(); await flush();
});

test('reset before the send microtask never emits the queued nonzero move', async () => {
  const calls = [];
  const sender = new C.ManualSender(async value => { calls.push(value.kind); });
  sender.allowed = true;
  sender.set({ vx: .1, vy: 0, vyaw: 0 }); sender.tick(); sender.reset();
  await flush();
  assert.deepEqual(calls, ['release']);
});

test('custom signal port and waitOpen require a real control channel, not only a websocket', async () => {
  const { rtc } = client();
  rtc.connect('192.168.1.2', 9443);
  assert.equal(rtc.ws.url, 'ws://192.168.1.2:9443');
  let opened = false;
  const waiting = rtc.waitOpen(1000).then(() => { opened = true; });
  await rtc.signal({ type: 'welcome' });
  await flush(); assert.equal(opened, false);
  await rtc.signal({ type: 'sessionStarted', sessionId: 'ready' });
  await flush(); assert.equal(opened, false);
  const dc = { label: 'control', readyState: 'open', send() {} };
  rtc.pc.ondatachannel({ channel: dc }); dc.onopen();
  await waiting;
  assert.equal(opened, true);
  rtc.close();
});

test('waitOpen rejects timeout, close and missing producers', async () => {
  const { rtc } = client();
  await assert.rejects(rtc.waitOpen(5), /控制通道连接超时/);
  const closed = assert.rejects(rtc.waitOpen(1000), /关闭/);
  rtc.close(); await closed;
  rtc.connect('192.168.1.2');
  const missing = assert.rejects(rtc.waitOpen(1000), /未发现/);
  await rtc.signal({ type: 'list', producers: [] }); await missing;
  rtc.close();
});

test('RPC errors preserve protocol codes and notifications support disposable listeners', async () => {
  const { rtc } = client();
  await rtc.signal({ type: 'sessionStarted', sessionId: 'codes' });
  const sent = [];
  const dc = { readyState: 'open', send: value => sent.push(JSON.parse(value)) };
  rtc.pc.ondatachannel({ channel: dc });
  const result = rtc.rpc('robot.health');
  dc.onmessage({ data: JSON.stringify({ id: sent[0].id, error: { code: 14, message: 'permission', data: { detail: 'test' } } }) });
  await assert.rejects(result, error => error.code === 14 && error.data.detail === 'test');
  const notifications = [];
  const remove = rtc.onNotification((method, params) => notifications.push([method, params]));
  dc.onmessage({ data: JSON.stringify({ method: 'robot.state', params: { t: 1 } }) });
  remove();
  dc.onmessage({ data: JSON.stringify({ method: 'robot.state', params: { t: 2 } }) });
  assert.deepEqual(notifications, [['robot.state', { t: 1 }]]);
  rtc.close();
});

test('camera data-channel startup sends media.video only, without touching robotd', async () => {
  const { rtc } = client();
  await rtc.signal({ type: 'sessionStarted', sessionId: 'camera-only' });
  const sent = [];
  const dc = { readyState: 'open', send: value => sent.push(JSON.parse(value)) };
  rtc.pc.ondatachannel({ channel: dc });
  dc.onopen();
  assert.deepEqual(sent.map(message => message.method), ['media.video']);
  dc.onmessage({ data: JSON.stringify({ jsonrpc: '2.0', id: sent[0].id, result: { width: 1280, height: 720, rotate: 90 } }) });
  await flush();
  rtc.close();
});

test('a failed old release cannot clear a new joystick generation; current release errors still report', async () => {
  for (const takeover of [true, false]) {
    const errors = [], calls = [];
    let failRelease;
    const sender = new C.ManualSender(value => {
      calls.push(value.kind);
      if (value.kind === 'release') return new Promise((resolve, reject) => { failRelease = reject; });
      return Promise.resolve();
    }, error => { errors.push(error.message); sender.value = { vx: 0, vy: 0, vyaw: 0 }; });
    sender.allowed = true;
    sender.set({ vx: .1, vy: 0, vyaw: 0 }); sender.tick(); await flush();
    sender.reset(); await flush();
    if (takeover) {
      sender.reset();
      sender.set({ vx: 0, vy: -.1, vyaw: 0 });
    }
    failRelease(new Error('old release failed')); await flush();
    assert.deepEqual(errors, takeover ? [] : ['old release failed']);
    assert.equal(sender.value.vy, takeover ? -.1 : 0);
    assert.equal(sender.releasing, false);
    if (takeover) { sender.tick(); await flush(); assert.deepEqual(calls, ['manual', 'release', 'manual']); }
  }
});


test('battery board labels distinguish missing data, absent hardware, low voltage and shutdown acknowledgement', () => {
  assert.deepEqual(C.powerLabels(null), { source: '来源未知', status: '状态未知' });
  assert.deepEqual(C.powerLabels({ power_board: { connected: false }, battery: { source: 'servo' } }), { source: '舵机', status: '未连接' });
  assert.deepEqual(C.powerLabels({ power_board: { connected: true }, battery: { source: 'imu' } }), { source: '陀螺仪板', status: '在线' });
  assert.equal(C.powerLabels({ power_board: { shutdown_pending: true } }).status, '低电量，等待关机确认');
  assert.equal(C.powerLabels({ power_board: { shutdown_requested: true } }).status, '检测板请求关机');
  assert.deepEqual(C.powerLabels({ power_board: { shutdown_acknowledged: true }, battery: { source: 'power_board' } }), { source: '电量检测板', status: '已确认关机' });
});
