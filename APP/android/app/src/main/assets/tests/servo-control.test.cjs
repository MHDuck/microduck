'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { ServoController, IDS } = require('../servo-control.js');

function fixture() {
  let clock = 1000, active = false, guard = true;
  const calls = [];
  const joints = IDS.map((id, index) => ({ id, index, name: `servo_${id}`, min: -.5, max: .5, position: .1, target: .1, enabled: false }));
  const value = () => ({ accepted: true, active, fresh: true, lease_ms: 1500, joints: joints.map(j => ({ ...j })) });
  const rpc = async (method, params) => {
    assert.equal(method, 'robot.joints'); calls.push(params);
    if (params.op === 'begin') { active = true; return { ...value(), token: 'session1' }; }
    if (params.op === 'release' && params.id === undefined) active = false;
    if (params.op === 'set') { const j = joints.find(j => j.id === params.id); j.target = params.radians; j.enabled = true; }
    return value();
  };
  const c = new ServoController({ rpc, now: () => clock, guard: () => { if (!guard) throw new Error('voice enabled'); } });
  c.connected = true;
  return { c, calls, joints, value, rpc, advance: ms => { clock += ms; }, block: () => { guard = false; } };
}

test('all 15 IDs include mouth 34; selection never sends a target, explicit apply sends only one radians goal', async () => {
  const { c, calls } = fixture();
  await c.tick(); assert.equal(c.joints.length, 15); assert.equal(IDS[9], 34); assert.ok(!IDS.includes(15));
  await c.select(20, true);
  assert.deepEqual(calls.map(c => c.op), ['status', 'begin']);
  assert.equal(c.targets.get(20), '5.7');
  c.edit(20, '-12.5'); assert.equal(calls.length, 2);
  await c.apply(20);
  assert.equal(calls.at(-1).op, 'set'); assert.equal(calls.at(-1).id, 20);
  assert.ok(Math.abs(calls.at(-1).radians + 12.5 * Math.PI / 180) < 1e-10);
  assert.ok(c.selected.has(20));
});

test('unchecked, empty, nonfinite, display-range and mechanical-range values never send set', async () => {
  const { c, calls } = fixture(); await c.tick();
  await assert.rejects(c.apply(30), /勾选/);
  c.edit(30, '5'); assert.equal(c.targets.size, 0);
  await c.select(30, true);
  for (const v of ['', 'NaN', 'Infinity', '181', '-181', '60', '-60']) {
    c.edit(30, v); await assert.rejects(c.apply(30), /角度|机械范围/);
  }
  assert.ok(!calls.some(p => p.op === 'set'));
});

test('unchecking releases just that ID and the last checkbox ends the session', async () => {
  const { c, calls } = fixture(); await c.tick(); await c.select(20, true); await c.select(34, true);
  await c.select(20, false); assert.equal(calls.at(-1).id, 20); assert.equal(calls.at(-1).op, 'release');
  assert.ok(c.selected.has(34));
  await c.select(34, false); assert.equal(calls.at(-1).id, undefined); assert.equal(c.token, null); assert.equal(c.selected.size, 0);
  const seqs = calls.filter(p => p.token).map(p => p.seq);
  assert.ok(seqs.every((v, i) => !i || v > seqs[i - 1]));
});

test('missing positions keep selections editable and allow explicit targets', async () => {
  const f = fixture();
  f.joints.forEach(j => { j.position = null; });
  f.c.rpc = async (...args) => ({ ...await f.rpc(...args), fresh: false });
  await f.c.tick(); await f.c.select(20, true);
  assert.equal(f.c.targets.get(20), '');
  f.c.edit(20, '8'); f.advance(500); await f.c.tick(); await f.c.apply(20);
  assert.equal(f.calls.at(-1).op, 'set'); assert.equal(f.c.token, 'session1'); assert.equal(f.c.live, false);
  f.block(); await assert.rejects(f.c.apply(20), /voice enabled/);
  f.c.rpc = async () => ({ accepted: false, active: false, reason: 'lease expired' });
  f.advance(500); await f.c.tick();
  assert.equal(f.c.token, null); assert.equal(f.c.selected.size, 0); assert.match(f.c.message, /lease expired/);
});

test('an unacknowledged target retries the same sequence after 500 ms; release cancels the retry', async () => {
  for (const cancel of [false, true]) {
    const f = fixture(); await f.c.tick(); await f.c.select(20, true);
    const sends = [];
    f.c.rpc = async (method, params) => {
      if (params.op === 'set') {
        sends.push({ params, at: performance.now() });
        if (sends.length === 1) throw new Error('lost reply');
      }
      return f.rpc(method, params);
    };
    const pending = f.c.apply(20);
    await new Promise(resolve => setTimeout(resolve, 25));
    if (cancel) await f.c.release();
    await pending;
    if (cancel) assert.equal(sends.length, 1);
    else {
      assert.equal(sends.length, 2); assert.deepEqual(sends[0].params, sends[1].params);
      assert.ok(sends[1].at - sends[0].at >= 490); assert.ok(f.c.selected.has(20));
    }
  }
});

test('late begin reply after pause releases its token without restoring selection', async () => {
  const f = fixture(); await f.c.tick(); let finish;
  f.c.rpc = async (method, params) => {
    if (params.op === 'begin') return new Promise(resolve => { finish = resolve; });
    return f.rpc(method, params);
  };
  const selecting = f.c.select(20, true);
  await f.c.release(); finish({ ...f.value(), active: true, token: 'late-token' }); await selecting;
  await Promise.resolve();
  assert.equal(f.c.token, null); assert.equal(f.c.selected.size, 0);
  assert.deepEqual(f.calls.at(-1), { op: 'release', token: 'late-token', seq: 1 });
});

test('late apply response after disconnect cannot restore the session or enabled controls', async () => {
  const f = fixture(); await f.c.tick(); await f.c.select(20, true); let finish;
  f.c.rpc = async (method, params) => params.op === 'set' ? new Promise(resolve => { finish = resolve; }) : f.rpc(method, params);
  const applying = f.c.apply(20); f.c.disconnect(); finish({ ...f.value(), active: true }); await applying;
  assert.equal(f.c.connected, false); assert.equal(f.c.token, null); assert.equal(f.c.selected.size, 0);
});

test('late rejected begin cannot cancel a newer session', async () => {
  const f = fixture(); await f.c.tick(); let rejectOld;
  f.c.rpc = async (method, params) => params.op === 'begin' ? new Promise((_resolve, reject) => { rejectOld = reject; }) : f.rpc(method, params);
  const old = f.c.select(20, true);
  const rejected = assert.rejects(old, /old failure/);
  await f.c.release();
  f.c.rpc = f.rpc; await f.c.select(34, true);
  const before = f.calls.length;
  rejectOld(new Error('old failure')); await rejected;
  assert.equal(f.c.token, 'session1'); assert.ok(f.c.selected.has(34));
  assert.equal(f.calls.length, before, 'An old failure must not send release for the new token');
});

test('old firmware remains read-only and does not repeatedly probe or affect other controls', async () => {
  let requests = 0;
  const c = new ServoController({ rpc: async () => { requests++; throw Object.assign(new Error('method not found'), { code: -32601 }); } });
  c.connected = true; await c.tick(); await c.tick();
  assert.equal(requests, 1); assert.equal(c.available, false); assert.match(c.message, /更新/);
  await assert.rejects(c.select(20, true), /舵机映射/);
  c.observe({ t: 1, joints: IDS.map(() => .2) }); assert.equal(c.observed.length, 15); assert.equal(c.live, false);
});

test('partial, duplicate or mismatched joint metadata cannot unlock controls', async () => {
  const f = fixture(); f.joints[9].id = 15;
  await f.c.tick(); assert.equal(f.c.live, false); assert.equal(f.c.available, null);
  assert.match(f.c.message, /映射或限位/);
  await assert.rejects(f.c.select(34, true), /舵机映射/);
});

test('a foreign active session cannot be taken over', async () => {
  const f = fixture(); await f.c.tick(); f.c.active = true;
  await assert.rejects(f.c.select(20, true), /其它控制端/);
  assert.deepEqual(f.calls.map(p => p.op), ['status']);
});
