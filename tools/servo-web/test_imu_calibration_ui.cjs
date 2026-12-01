// node --test test_imu_calibration_ui.cjs — mock DOM/network only, no browser or hardware.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, 'board_panel.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));
const saved = (pitch, roll) => ({pitch_rad:pitch*Math.PI/180, roll_rad:roll*Math.PI/180});
const response = (data, status=200) => ({ok:status < 400, status, json:async () => data});
const board = (bno={}) => ({enabled:true, sensors:{
  bno085:{status:'live', age_ms:10, accel_age_ms:20, tilt:saved(1.5, 0.25), message:'', ...bno},
  lsm6dsv16x:{status:'starting', message:''}, vl53l5cx:{status:'starting', message:''},
}, media:{busy:false, audio:{status:'idle'}, camera:{status:'idle'}, files:{}}});

async function page(calibration={supported:true, calibration:saved(4.5, -2.25)}) {
  const elements = new Map(), requests = [], timers = [];
  function element() {
    return {textContent:'', hidden:false, disabled:false, style:{}, attributes:{}, listeners:{},
      appendChild() {}, getAttribute(name) { return this.attributes[name]; },
      setAttribute(name, value) { this.attributes[name] = value; },
      addEventListener(name, handler) { this.listeners[name] = handler; }};
  }
  function get(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  }
  const state = {board:board(), boardError:null, post:async () => response({supported:true, calibration:saved(0, 0)})};
  vm.runInNewContext(source, {
    document:{getElementById:get, querySelectorAll:() => [], createElement:element},
    AbortSignal:{timeout:() => ({})}, setTimeout:callback => timers.push(callback),
    fetch:async (url, options) => {
      requests.push({url, options});
      if (url === '/api/board') {
        if (state.boardError) throw state.boardError;
        return response(state.board);
      }
      assert.equal(url, '/api/imu/calibration');
      return options.method === 'POST' ? state.post() : response(calibration);
    },
  });
  await flush();
  return {get, state, requests, click:(id='imuRecordOffset') => get(id).listeners.click(),
    posts:() => requests.filter(request => request.options.method === 'POST'),
    poll:async () => { assert.ok(timers.length); await timers.shift()(); await flush(); }};
}

test('GET displays previously saved pitch and roll and enables recording for fresh hardware', async () => {
  const ui = await page();
  assert.match(ui.get('imuCalibrationSaved').textContent, /俯仰 4\.50° · 横滚 -2\.25°/);
  assert.equal(ui.get('imuCalibration').hidden, false);
  assert.equal(ui.get('imuRecordOffset').disabled, false);
  assert.equal(ui.get('imuCalibrateThreshold').disabled, false);
  assert.match(ui.get('imuLiveTilt').textContent, /俯仰 1\.50° · 横滚 0\.25°/);
  assert.match(ui.get('imuAccelerationSaved').textContent, /尚未记录/);
  assert.equal(ui.requests.filter(request => request.url === '/api/imu/calibration').length, 1);
});

test('click sends empty JSON, disables duplicate recording and shows saved result on success', async () => {
  const ui = await page();
  let finish;
  ui.state.post = () => new Promise(resolve => { finish = resolve; });
  const recording = ui.click();
  assert.equal(ui.get('imuRecordOffset').disabled, true);
  assert.equal(ui.get('imuCalibrateThreshold').disabled, true);
  assert.match(ui.get('imuRecordOffset').textContent, /正在记录/);
  await ui.click();
  assert.equal(ui.posts().length, 1);
  const {options} = ui.posts()[0];
  assert.equal(options.headers['Content-Type'], 'application/json');
  assert.equal(options.body, '{}');
  assert.deepEqual(JSON.parse(options.body), {});
  finish(response({supported:true, calibration:saved(-1.25, 3)}));
  await recording;
  assert.match(ui.get('imuCalibrationSaved').textContent, /俯仰 -1\.25° · 横滚 3\.00°/);
  assert.match(ui.get('imuCalibrationResult').textContent, /偏移已保存/);
  assert.equal(ui.get('imuRecordOffset').disabled, false);
  assert.equal(ui.get('imuRecordOffset').textContent, '记录偏移');
});

test('threshold button precedes tilt and records its independent calibration', async () => {
  assert.match(html, /<button id="imuCalibrateThreshold" disabled>阈值校准<\/button>\s*<button id="imuRecordOffset" disabled>记录偏移<\/button>/);
  const ui = await page();
  let finish;
  ui.state.post = () => new Promise(resolve => { finish = resolve; });
  const recording = ui.click('imuCalibrateThreshold');
  assert.equal(ui.get('imuCalibrateThreshold').disabled, true);
  assert.equal(ui.get('imuRecordOffset').disabled, true);
  assert.match(ui.get('imuCalibrationResult').textContent, /正在采集静止加速度/);
  await ui.click();
  assert.equal(ui.posts().length, 1);
  assert.deepEqual(JSON.parse(ui.posts()[0].options.body), {kind:'acceleration'});
  finish(response({supported:true, calibration:{...saved(4.5, -2.25),
    acceleration:{mean_g:1.114, excess_g:0.114, samples:80, recorded_at:'2026-12-01T00:00:00Z'}}}));
  await recording;
  assert.match(ui.get('imuCalibrationSaved').textContent, /俯仰 4\.50° · 横滚 -2\.25°/);
  assert.match(ui.get('imuAccelerationSaved').textContent, /静止平均 1\.114 g · 余量 0\.114 g/);
  assert.match(ui.get('imuCalibrationResult').textContent, /加速度阈值校准已保存/);
  assert.equal(ui.get('imuCalibrateThreshold').disabled, false);
  assert.equal(ui.get('imuRecordOffset').disabled, false);
});

test('acceleration-only calibration never claims tilt was recorded', async () => {
  const ui = await page({supported:true, calibration:{...saved(0, 0), tilt_recorded:false,
    acceleration:{mean_g:1.1, excess_g:0.1, samples:80, recorded_at:'2026-12-01T00:00:00Z'}}});
  assert.match(ui.get('imuCalibrationSaved').textContent, /尚未记录安装偏移/);
  assert.match(ui.get('imuAccelerationSaved').textContent, /静止平均 1\.100 g/);
});

test('accelerometer freshness controls threshold recording separately from tilt', async () => {
  const ui = await page();
  for (const accel_age_ms of [101, null, undefined]) {
    ui.state.board = board({accel_age_ms});
    await ui.poll();
    assert.equal(ui.get('imuCalibrateThreshold').disabled, true);
    assert.equal(ui.get('imuRecordOffset').disabled, false);
    await ui.click('imuCalibrateThreshold');
    assert.equal(ui.posts().length, 0);
  }
  ui.state.board = board({tilt:null});
  await ui.poll();
  assert.equal(ui.get('imuLiveTilt').textContent, '实时机身姿态 · 俯仰 —° · 横滚 —°');
  assert.equal(ui.get('imuCalibrateThreshold').disabled, false);
});

test('failed POST preserves displayed calibration and restores recording button', async () => {
  const ui = await page();
  const before = ui.get('imuCalibrationSaved').textContent;
  ui.state.post = async () => response({error:'姿态变化超过 1°'}, 409);
  await ui.click();
  assert.equal(ui.get('imuCalibrationSaved').textContent, before);
  assert.match(ui.get('imuCalibrationResult').textContent, /记录失败：姿态变化超过 1°/);
  assert.equal(ui.get('imuRecordOffset').disabled, false);
});

test('stale samples, offline polling and disabled board prevent recording', async () => {
  const ui = await page();
  for (const bno of [{age_ms:101}, {status:'stale'}, {age_ms:null}]) {
    ui.state.board = board(bno);
    await ui.poll();
    assert.equal(ui.get('imuRecordOffset').disabled, true);
    assert.equal(ui.get('imuCalibrateThreshold').disabled, true);
    assert.match(ui.get('imuLiveTilt').textContent, /俯仰 —° · 横滚 —°/);
    await ui.click();
    assert.equal(ui.posts().length, 0);
  }
  ui.state.board = board();
  await ui.poll();
  assert.equal(ui.get('imuRecordOffset').disabled, false);
  ui.state.boardError = new Error('network offline');
  await ui.poll();
  assert.equal(ui.get('imuRecordOffset').disabled, true);
  assert.equal(ui.get('imuCalibrateThreshold').disabled, true);
  assert.match(ui.get('imuLiveTilt').textContent, /俯仰 —° · 横滚 —°/);
  assert.match(ui.get('boardConnection').textContent, /连接中断/);
  ui.state.boardError = null;
  ui.state.board = board();
  await ui.poll();
  assert.equal(ui.get('imuRecordOffset').disabled, false);
  ui.state.board = {enabled:false};
  await ui.poll();
  assert.equal(ui.get('imuRecordOffset').disabled, true);
  assert.equal(ui.get('imuCalibrateThreshold').disabled, true);
  assert.match(ui.get('imuLiveTilt').textContent, /俯仰 —° · 横滚 —°/);
});

test('unsupported source keeps its explanation visible and forbids recording', async () => {
  const ui = await page({supported:false, calibration:null, error:'仅支持 BNO085 实机采样'});
  assert.equal(ui.get('imuCalibration').hidden, false);
  assert.match(ui.get('imuCalibrationResult').textContent, /仅支持 BNO085 实机采样/);
  assert.equal(ui.get('imuRecordOffset').disabled, true);
  await ui.click();
  assert.equal(ui.posts().length, 0);
});
