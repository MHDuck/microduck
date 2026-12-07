'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { Monitor, normalize, render, STALE_MS } = require('../diagnostics.js');
const healthy = () => ({ robot: { available: true, diagnostics_supported: true, diagnostics: [] }, media: {
  diagnostics: [], camera: { device: '/dev/video0', present: true }, microphone: { device: 'hw:0', present: true }, pipeline: { state: 'running' }
} });
const faults = [
  { code: 'imu.not_ready', severity: 'error', device: 'imu', message: 'IMU 未就绪' },
  { code: 'servo.missing', severity: 'error', device: 'servo', servo_id: 30, message: '舵机未响应' },
  { code: 'servo.overcurrent', severity: 'error', device: 'servo', servo_id: 31, message: '舵机过流' },
  { code: 'power.low_voltage', severity: 'warning', device: 'power', message: '电压过低' },
  { code: 'camera.missing', severity: 'error', device: 'camera', message: '相机未枚举' },
  { code: 'microphone.missing', severity: 'warning', device: 'microphone', message: '麦克风未枚举' }
];
function withFaults() { const p = healthy(); p.robot.diagnostics = faults.slice(0, 4); p.media.diagnostics = faults.slice(4); return p; }
function setup(fetch) { let now = 100; const m = new Monitor(fetch, () => {}, () => now); m.start('192.0.2.1'); return { m, advance: ms => { now += ms; } }; }

test('six hardware fault classes preserve severity and servo IDs, with media enumeration limits', () => {
  const result = normalize(withFaults());
  assert.equal(result.items.length, 6);
  for (const fault of faults) assert.deepEqual(result.items.find(item => item.code === fault.code), fault);
  assert.match(result.details, /枚举仅确认设备节点/);
  assert.match(result.details, /不能确认物理接线、画面或拾音正常/);
});

test('unknown fields and old robot.health cannot become healthy', () => {
  const payload = healthy(); delete payload.robot.diagnostics_supported; delete payload.robot.diagnostics;
  assert.equal(normalize(payload).unknown, true);
  payload.robot.available = false; payload.robot.error = 'robotd 未启动';
  payload.media.camera.present = null; delete payload.media.microphone;
  const result = normalize(payload);
  assert.equal(result.items.filter(item => item.severity === 'info').length, 3);
  assert.match(result.items[0].message, /robotd 未启动/);
  assert(!result.items.some(item => item.code.includes('imu')));
});

test('missing media and failed pipeline never report an empty healthy result', () => {
  const payload = healthy(); payload.media.camera.present = false; payload.media.pipeline = { state: 'failed', error: 'video init failed' };
  assert.equal(normalize(payload).items.length, 2);
});

test('unsupported HTTP endpoint is unknown and retains previous faults as expired', async () => {
  let payload = { supported: false, error: '当前鸭子软件不支持硬件诊断（HTTP 404）' };
  const { m } = setup(async () => payload);
  await m.poll(); assert.equal(m.view().title, '诊断不可用'); assert.equal(m.view().level, 'unknown');
  payload = withFaults(); await m.poll(); assert.equal(m.view().title, '6 项异常');
  payload = { supported: false }; await m.poll();
  assert.equal(m.view().title, '数据已过期'); assert.equal(m.view().items.length, 6);
});

test('timeout, age and disconnect retain faults; fresh recovery clears only resolved faults', async () => {
  let payload = withFaults(), fail = false;
  const { m, advance } = setup(async () => { if (fail) throw new Error('网络超时'); return payload; });
  await m.poll(); advance(STALE_MS + 1); assert.equal(m.view().stale, true); assert.equal(m.view().items.length, 6);
  await m.poll(); assert.equal(m.view().stale, false);
  fail = true; await m.poll(); assert.equal(m.view().stale, true); assert.match(m.view().note, /网络超时/);
  m.stop(); assert.equal(m.view().items.length, 6);
  m.start('192.0.2.1'); fail = false; payload = healthy(); payload.robot.diagnostics = [faults[1]];
  await m.poll(); assert.equal(m.view().stale, false); assert.deepEqual(m.view().items, [faults[1]]);
  payload = healthy(); await m.poll(); assert.equal(m.view().title, '未发现已知故障'); assert.deepEqual(m.view().items, []);
});

test('polls never overlap and old device replies cannot overwrite the new selection', async () => {
  let resolve, calls = 0;
  const { m } = setup(() => { calls++; return new Promise(done => { resolve = done; }); });
  const first = m.poll(); await m.poll(); assert.equal(calls, 1);
  m.start('192.0.2.2'); resolve(withFaults()); await first;
  assert.equal(m.view().title, '状态未知'); assert.deepEqual(m.view().items, []);
  const second = m.poll(); assert.equal(calls, 2); resolve(healthy()); await second;
  assert.equal(m.view().title, '未发现已知故障');
});

test('malformed success does not erase previous faults', async () => {
  let payload = withFaults(); const { m } = setup(async () => payload);
  await m.poll(); payload = { ok: true }; await m.poll();
  assert.equal(m.view().stale, true); assert.equal(m.view().items.length, 6);
});

test('robotd going unavailable is not recovery; prior servo faults remain expired until confirmed', async () => {
  let payload = withFaults(); const { m } = setup(async () => payload);
  await m.poll(); payload = healthy(); payload.robot = { available: false, diagnostics_supported: false, diagnostics: [], error: 'robotd 未响应' };
  await m.poll(); assert.equal(m.view().stale, true);
  assert.ok(m.view().items.some(item => item.code === 'servo.missing'));
  assert.match(m.view().note, /本次未能确认恢复/);
  payload = healthy(); await m.poll(); assert.equal(m.view().stale, false); assert.deepEqual(m.view().items, []);
});

test('hardware_stale keeps prior servo IDs until a fresh hardware snapshot confirms recovery', async () => {
  let payload = healthy();
  payload.robot.diagnostics = [{ ...faults[1], servo_id: 20 }];
  const { m } = setup(async () => payload);
  await m.poll();
  payload = healthy();
  payload.robot.diagnostics = [{ code: 'hardware_stale', severity: 'warning', device: 'robotd', message: '硬件快照已过期' }];
  await m.poll();
  assert.equal(m.view().title, '数据已过期');
  assert.ok(m.view().items.some(item => item.code === 'servo.missing' && item.servo_id === 20));
  assert.ok(m.view().items.some(item => item.code === 'hardware_stale'));
  assert.ok(!m.view().items.some(item => item.code === 'app.robot_unknown'));
  payload = healthy(); await m.poll();
  assert.equal(m.view().stale, false); assert.deepEqual(m.view().items, []);
  const initial = setup(async () => ({ ...healthy(), robot: { available: true, diagnostics_supported: true,
    diagnostics: [{ code: 'hardware_stale', severity: 'warning', device: 'robotd', message: '硬件快照已过期' }] } }));
  await initial.m.poll(); assert.equal(initial.m.view().title, '数据已过期');
});

test('control and system DOM cards render errors as text, then remove resolved rows', async () => {
  class Element { constructor() { this.children = []; this.textContent = ''; } append(...items) { this.children.push(...items); } replaceChildren() { this.children = []; } }
  const elements = new Map();
  const document = { getElementById(id) { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); }, createElement() { return new Element(); } };
  let payload = withFaults(); payload.robot.diagnostics[0] = { ...faults[0], message: '<img onerror=alert(1)>' };
  const { m } = setup(async () => payload); m.render = view => render(document, ['controlHardware', 'systemHardware'], view);
  await m.poll();
  for (const id of ['controlHardware', 'systemHardware']) {
    assert.equal(elements.get(id + 'Badge').textContent, '6 项异常');
    assert.equal(elements.get(id + 'List').children[0].children[1].textContent, '<img onerror=alert(1)>');
  }
  payload = healthy(); await m.poll();
  for (const id of ['controlHardware', 'systemHardware']) { assert.equal(elements.get(id + 'List').children.length, 0); assert.equal(elements.get(id + 'List').hidden, true); }
});
