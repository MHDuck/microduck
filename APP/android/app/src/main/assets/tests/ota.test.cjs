'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { Controller, RELEASES_URL, outcomeText, statusOf, hardwareText } = require('../ota.js');
const available = { state: 'available', installed: '0.9.0', candidate: '0.10.0', changelog: '修复连接\n<img src=x onerror=alert(1)>', mandatory: false };
const idle = { value: [{ component: 'daemon', installed: '0.9.0', phase: 'idle', last_attempt: null }] };
const flush = () => new Promise(resolve => setImmediate(resolve));
const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };
function setup(respond = method => method === 'update.status' ? idle : available, prepare = async () => {}) {
  const calls = [];
  const controller = new Controller({ rpc: async (...args) => { calls.push(args); return respond(...args); }, prepare });
  controller.connection('duck-a', 'ble');
  return { controller, calls };
}

test('origin release address, native array wrapper and signed release notes', async () => {
  assert.equal(RELEASES_URL, 'https://gitee.com/offerexe/microduck_rust/releases');
  assert.equal(statusOf(idle).component, 'daemon');
  assert.throws(() => statusOf({}), /状态/);
  const { controller: c, calls } = setup();
  await c.check();
  assert.equal(c.installed, '0.9.0'); assert.equal(c.candidate, '0.10.0');
  assert.equal(c.notes, available.changelog); assert.equal(c.busy, false);
  assert.deepEqual(calls.map(c => c[0]), ['update.status', 'update.check']);
});

test('apply pins the reviewed version, reports progress, submits only once', async () => {
  const result = deferred(); let prepared = 0;
  const { controller: c, calls } = setup(method => method === 'update.apply' ? result.promise : method === 'update.status' ? idle : available, async () => { prepared++; });
  await c.check();
  await c.apply('0.11.0'); assert.equal(prepared, 0);
  const applying = c.apply('0.10.0'); await flush();
  await c.apply('0.10.0');
  c.progress({ component: 'daemon', phase: 'downloading', percent: 42, detail: '下载中' });
  assert.equal(c.percent, 42); assert.match(c.text, /42%/);
  c.progress({ component: 'other', phase: 'downloading', percent: 99 });
  assert.equal(c.percent, 42);
  assert.deepEqual(calls.find(c => c[0] === 'update.apply')[1], { component: 'daemon', target: { exact: '0.10.0' }, options: {} });
  result.resolve({ outcome: 'applied', from: '0.9.0', to: '0.10.0' }); await applying;
  assert.equal(prepared, 1); assert.equal(c.installed, '0.10.0'); assert.equal(c.applying, false); assert.equal(c.candidate, null);
});

test('disconnected and switched devices ignore stale responses and never replay apply', async () => {
  const result = deferred();
  const { controller: c, calls } = setup(method => method === 'update.apply' ? result.promise : method === 'update.status' ? idle : available);
  await c.check(); const applying = c.apply('0.10.0'); await flush();
  c.connection('duck-a', 'lan'); assert.match(c.text, /可能仍在继续/);
  c.connection('duck-b', 'ble');
  result.resolve({ outcome: 'applied', to: '0.10.0' }); await applying;
  assert.equal(c.installed, null); assert.equal(c.candidate, null);
  assert.equal(calls.filter(c => c[0] === 'update.apply').length, 1);
  const status = deferred(); const other = setup(() => status.promise).controller;
  const checking = other.check(); other.connection('duck-b', 'ble');
  status.resolve(idle); await checking;
  assert.equal(other.installed, null); assert.equal(other.candidate, null);
});

test('busy backend, unsupported firmware, incompatible versions and network errors cannot install', async () => {
  const busy = setup(() => [{ ...idle.value[0], phase: 'health_gate' }]);
  await busy.controller.check(); assert.equal(busy.calls.length, 1); assert.match(busy.controller.text, /检查运行状态/);
  for (const response of [ { state: 'up_to_date', installed: '0.10.0' }, { state: 'incompatible', candidate: '0.10.0', reason: '硬件版本' }, {} ]) {
    const { controller: c } = setup(method => method === 'update.status' ? idle : response);
    await c.check(); assert.equal(c.candidate, null); assert.equal(c.busy, false);
  }
  const { controller: c, calls } = setup(() => { throw new Error('仓库不可访问'); });
  await c.check(); await c.apply('0.10.0');
  assert.match(c.text, /仓库不可访问/); assert.equal(calls.length, 1);
});

test('prepare failure prevents submission, uncertain apply and rollback remain visible', async () => {
  const blocked = setup(undefined, async () => { throw new Error('正在运动'); });
  await blocked.controller.check(); await blocked.controller.apply('0.10.0');
  assert.match(blocked.controller.text, /尚未提交/); assert.equal(blocked.calls.length, 4);
  const lost = setup(method => { if (method === 'update.apply') throw new Error('连接中断'); return method === 'update.status' ? idle : available; });
  await lost.controller.check(); await lost.controller.apply('0.10.0');
  assert.match(lost.controller.text, /不会自动重试/); assert.equal(lost.controller.candidate, null);
  assert.match(outcomeText({ outcome: 'rolled_back', reverted_to: '0.9.0', reason: '健康检查失败' }), /已回退到 0.9.0/);
  assert.match(outcomeText({ outcome: 'stuck', reason: '磁盘故障' }), /无法回退/);
  assert.throws(() => outcomeText({}), /重新查询/);
});

test('reconnection can show a completed rollback from persistent board history', async () => {
  const { controller: c } = setup(method => method === 'update.status' ? [{ ...idle.value[0], last_attempt: { outcome: { kind: 'rolled_back', reason: '健康检查失败' } } }] : available);
  await c.check(); assert.match(c.text, /最近一次：已回退（健康检查失败）/);
});

test('hardware displays V1 for older boards and V2 only when reported explicitly', async () => {
  for (const revision of [1, 2, undefined, '2', 3]) {
    const { controller: c } = setup(method => method === 'update.status'
      ? [{ ...idle.value[0], hardware_revision: revision }] : available);
    assert.equal(hardwareText(c.hardwareRevision), 'V1');
    await c.check();
    assert.equal(hardwareText(c.hardwareRevision), revision === 2 ? 'V2' : 'V1');
    c.connection('duck-v2-in-name', null);
    assert.equal(hardwareText(c.hardwareRevision), 'V1');
  }
});

test('LAN can look up an update and a new BLE connection must check it again before installing', async () => {
  const { controller: c, calls } = setup();
  c.connection('duck-a', 'lan');
  await c.check();
  assert.equal(c.candidate, available.candidate);
  assert.match(c.text, /连接蓝牙后可安装/);
  await c.apply(available.candidate);
  assert.deepEqual(calls.map(call => call[0]), ['update.status', 'update.check']);
  c.connection('duck-a', 'ble');
  await c.apply(available.candidate);
  assert.equal(c.candidate, null);
  assert.equal(calls.length, 2);
});

test('V1 incompatible V2 candidate never enables install or submits apply', async () => {
  const { controller: c, calls } = setup(method => method === 'update.status'
    ? [{ ...idle.value[0], hardware_revision: 1 }]
    : { state: 'incompatible', candidate: '0.10.6', reason: '未检测到 /dev/ttyS5，V1 硬件不可安装 V2 更新' });
  await c.check(); await c.apply('0.10.6');
  assert.equal(c.candidate, null);
  assert.match(c.text, /ttyS5.*V1.*V2/);
  assert.equal(calls.some(([method]) => method === 'update.apply'), false);
});

test('confirmation rechecks hardware compatibility before preparing or submitting', async () => {
  let checking = 0, prepared = false;
  const { controller: c, calls } = setup(method => {
    if (method === 'update.status') return [{ ...idle.value[0], hardware_revision: checking ? 1 : 2 }];
    return ++checking === 1 ? available
      : { state: 'incompatible', candidate: available.candidate, reason: '未检测到 /dev/ttyS5，拒绝 V2 更新' };
  }, async () => { prepared = true; });
  await c.check(); assert.equal(c.hardwareRevision, 2);
  await c.apply(available.candidate);
  assert.equal(prepared, false); assert.equal(c.hardwareRevision, 1);
  assert.match(c.text, /尚未提交.*ttyS5/);
  assert.equal(calls.some(([method]) => method === 'update.apply'), false);
});

test('V1 and older firmware can still install their own compatible channel updates', async () => {
  for (const revision of [1, undefined]) {
    const { controller: c, calls } = setup(method => method === 'update.status'
      ? [{ ...idle.value[0], hardware_revision: revision }]
      : method === 'update.apply' ? { outcome: 'applied', to: available.candidate } : available);
    await c.check(); await c.apply(available.candidate);
    assert.equal(calls.filter(([method]) => method === 'update.apply').length, 1);
    assert.match(c.text, /升级完成/);
  }
});

test('changed candidate and direct backend hardware rejection remain blocked and visible', async () => {
  let checking = 0;
  const changed = setup(method => method === 'update.status' ? idle
    : ++checking === 1 ? available : { ...available, candidate: '0.10.7' });
  await changed.controller.check(); await changed.controller.apply(available.candidate);
  assert.match(changed.controller.text, /可用版本已变化/);
  assert.equal(changed.calls.some(([method]) => method === 'update.apply'), false);
  const late = setup(method => {
    if (method === 'update.apply') throw new Error('V1 hardware: /dev/ttyS5 is unavailable');
    return method === 'update.status' ? idle : available;
  });
  await late.controller.check(); await late.controller.apply(available.candidate);
  assert.match(late.controller.text, /V1 hardware.*ttyS5/);
  assert.equal(late.controller.candidate, null);
});
