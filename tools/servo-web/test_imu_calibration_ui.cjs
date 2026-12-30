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
const status = (extra={}) => ({
  supported:true, calibration:saved(4.5, -2.25),
  acceleration_active:false, acceleration_faces:[], acceleration_can_save:false, ...extra,
});
const response = (data, status=200) => ({ok:status < 400, status, json:async () => data});
const board = (bno={}) => ({enabled:true, sensors:{
  bno085:{status:'live', age_ms:10, accel_age_ms:20, gyro_age_ms:20, tilt:saved(1.5, 0.25), message:'', ...bno},
  lsm6dsv16x:{status:'starting', message:''}, vl53l5cx:{status:'starting', message:''},
}, media:{busy:false, audio:{status:'idle'}, camera:{status:'idle'}, files:{}}});

test('gyro quality is independent of live attitude and expires with gyro data', async () => {
  assert.match(html, /id="bnoGyroAccuracy"/);
  const ui = await page();
  const badge = ui.get('bnoGyroAccuracy');
  assert.equal(badge.textContent, '陀螺仪精度 —');
  for (const [level, name] of ['不可靠', '低', '中', '高'].entries()) {
    ui.state.board = board({gyro_accuracy:level});
    await ui.poll();
    assert.equal(badge.textContent, `陀螺仪精度 ${level}/3 · ${name}`);
    assert.equal(badge.style.color === 'var(--bad)', level === 0);
    assert.equal(ui.get('bnoStatus').textContent.includes('不可靠'), level === 0);
  }
  for (const extra of [{gyro_age_ms:101}, {status:'stale'}, {gyro_accuracy:4}]) {
    ui.state.board = board({gyro_accuracy:3, ...extra});
    await ui.poll();
    assert.equal(badge.textContent, '陀螺仪精度 —');
  }
  ui.state.boardError = new Error('offline');
  await ui.poll();
  assert.equal(badge.hidden, true);
});

async function page(calibration=status()) {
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
  const state = {board:board(), boardError:null, post:async () => response(status({calibration:saved(0, 0)}))};
  vm.runInNewContext(source, {
    document:{getElementById:get, querySelectorAll:() => [], createElement:element},
    AbortSignal:{timeout:() => ({})}, setTimeout:callback => timers.push(callback),
    fetch:async (url, options) => {
      requests.push({url, options});
      if (url === '/api/board') {
        if (state.boardError) throw state.boardError;
        return response(state.board);
      }
      if (url === '/api/board/bluetooth-name') {
        return options.method === 'POST' ? state.post() : response({name:'duck-1234'});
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

test('rename keeps edits across polls, saves once, and displays the name returned by configd', async () => {
  const ui = await page();
  const input = ui.get('bluetoothName');
  assert.equal(input.value, 'duck-1234');
  assert.equal(ui.get('bluetoothSave').disabled, true);
  input.value = '  小鸭-001  ';
  input.listeners.input();
  await ui.poll();
  assert.equal(input.value, '  小鸭-001  ');
  let finish;
  ui.state.post = () => new Promise(resolve => { finish = resolve; });
  const pending = ui.click('bluetoothSave');
  assert.equal(input.disabled, true);
  await ui.click('bluetoothSave');
  assert.equal(ui.posts().length, 1);
  assert.equal(ui.posts()[0].url, '/api/board/bluetooth-name');
  assert.deepEqual(JSON.parse(ui.posts()[0].options.body), {name:'小鸭-001'});
  finish(response({name:'实际名称'}));
  await pending;
  assert.equal(input.value, '实际名称');
  assert.match(ui.get('bluetoothResult').textContent, /重新扫描/);
  assert.equal(ui.get('bluetoothSave').disabled, true);
});

test('rename rejects invalid names and preserves the draft on service errors', async () => {
  const ui = await page(), input = ui.get('bluetoothName');
  for (const name of [' ', '鸭'.repeat(25)]) {
    input.value = name;
    input.listeners.input();
    await ui.click('bluetoothSave');
    assert.equal(ui.posts().length, 0);
  }
  input.value = '保留草稿';
  input.listeners.input();
  ui.state.post = async () => response({error:'configd 不可用'}, 503);
  await ui.click('bluetoothSave');
  assert.equal(input.value, '保留草稿');
  assert.match(ui.get('bluetoothResult').textContent, /configd 不可用/);
  await ui.click('bluetoothRead');
  assert.equal(input.value, 'duck-1234');
});

test('GET displays previously saved pitch and roll and enables recording for fresh hardware', async () => {
  const ui = await page();
  assert.match(ui.get('imuCalibrationSaved').textContent, /俯仰 4\.50° · 横滚 -2\.25°/);
  assert.equal(ui.get('imuCalibration').hidden, false);
  assert.equal(ui.get('imuRecordOffset').disabled, false);
  assert.equal(ui.get('imuStartAcceleration').disabled, false);
  assert.equal(ui.get('imuCaptureAcceleration').disabled, true);
  assert.equal(ui.get('imuSaveAcceleration').disabled, true);
  assert.match(ui.get('imuLiveTilt').textContent, /俯仰 1\.50° · 横滚 0\.25°/);
  assert.match(ui.get('imuAccelerationProgress').textContent, /等待开始芯片校准/);
  assert.equal(ui.requests.filter(request => request.url === '/api/imu/calibration').length, 1);
});

test('click sends empty JSON, disables duplicate recording and shows saved result on success', async () => {
  const ui = await page();
  let finish;
  ui.state.post = () => new Promise(resolve => { finish = resolve; });
  const recording = ui.click();
  assert.equal(ui.get('imuRecordOffset').disabled, true);
  assert.equal(ui.get('imuStartAcceleration').disabled, true);
  assert.match(ui.get('imuRecordOffset').textContent, /正在记录/);
  await ui.click();
  assert.equal(ui.posts().length, 1);
  const {options} = ui.posts()[0];
  assert.equal(options.headers['Content-Type'], 'application/json');
  assert.equal(options.body, '{}');
  assert.deepEqual(JSON.parse(options.body), {});
  finish(response(status({calibration:saved(-1.25, 3)})));
  await recording;
  assert.match(ui.get('imuCalibrationSaved').textContent, /俯仰 -1\.25° · 横滚 3\.00°/);
  assert.match(ui.get('imuCalibrationResult').textContent, /偏移已保存/);
  assert.equal(ui.get('imuRecordOffset').disabled, false);
  assert.equal(ui.get('imuRecordOffset').textContent, '记录偏移');
});

test('chip workflow starts, captures four faces and confirms flash save', async () => {
  assert.match(html, /<button id="imuStartAcceleration" disabled>开始芯片校准<\/button>/);
  assert.match(html, /<button id="imuCaptureAcceleration" disabled>采集这一面<\/button>/);
  assert.match(html, /<button id="imuSaveAcceleration" disabled>保存到芯片<\/button>/);
  assert.doesNotMatch(html, /阈值校准/);
  const ui = await page();
  const active = (faces=[], canSave=false) => status({
    acceleration_active:true, acceleration_faces:faces, acceleration_can_save:canSave,
  });
  ui.state.post = async () => response(active());
  await ui.click('imuStartAcceleration');
  assert.match(ui.get('imuCalibrationResult').textContent, /校准已开始/);
  assert.equal(ui.get('imuCaptureAcceleration').disabled, false);
  assert.equal(ui.get('imuSaveAcceleration').disabled, true);
  let finish;
  ui.state.post = () => new Promise(resolve => { finish = resolve; });
  const capture = ui.click('imuCaptureAcceleration');
  assert.equal(ui.get('imuCaptureAcceleration').disabled, true);
  assert.equal(ui.get('imuRecordOffset').disabled, true);
  assert.match(ui.get('imuCalibrationResult').textContent, /静止约 2 秒/);
  await ui.click('imuCaptureAcceleration');
  assert.equal(ui.posts().length, 2);
  const faces = ['Z-'];
  finish(response(active(faces)));
  await capture;
  assert.match(ui.get('imuAccelerationProgress').textContent, /已采集 1 面 · Z−/);
  ui.state.post = async () => response({...active(faces), error:'这一面已采集'}, 409);
  await ui.click('imuCaptureAcceleration');
  assert.match(ui.get('imuCalibrationResult').textContent, /采集失败：这一面已采集/);
  assert.match(ui.get('imuAccelerationProgress').textContent, /已采集 1 面/);
  for (const face of ['X+', 'X-', 'Y+']) {
    faces.push(face);
    ui.state.post = async () => response(active(faces, faces.length >= 4));
    await ui.click('imuCaptureAcceleration');
    assert.equal(ui.get('imuSaveAcceleration').disabled, faces.length < 4);
  }
  assert.match(ui.get('imuAccelerationProgress').textContent, /已采集 4 面 · X\+、X−、Y\+、Z−/);
  assert.match(ui.get('imuCalibrationResult').textContent, /可以保存到芯片/);
  ui.state.post = () => new Promise(resolve => { finish = resolve; });
  const save = ui.click('imuSaveAcceleration');
  assert.equal(ui.get('imuSaveAcceleration').disabled, true);
  assert.match(ui.get('imuCalibrationResult').textContent, /静止约 5 秒/);
  finish(response(status({acceleration_saved:true})));
  await save;
  assert.deepEqual(ui.posts().map(({options}) => JSON.parse(options.body).kind), [
    'acceleration-start', 'acceleration-face', 'acceleration-face', 'acceleration-face',
    'acceleration-face', 'acceleration-face', 'acceleration-save',
  ]);
  assert.match(ui.get('imuCalibrationSaved').textContent, /俯仰 4\.50° · 横滚 -2\.25°/);
  assert.match(ui.get('imuCalibrationResult').textContent, /已保存到 BNO085/);
  assert.match(ui.get('imuAccelerationProgress').textContent, /芯片已确认保存/);
  assert.equal(ui.get('imuSaveAcceleration').disabled, true);
  assert.equal(ui.get('imuRecordOffset').disabled, false);
});

test('incomplete, stale or unconfirmed chip state cannot claim a flash save', async () => {
  const active = status({calibration:null, acceleration_active:true, acceleration_faces:['X+', 'X-', 'Y+', 'Z+'],
    acceleration_can_save:true});
  const ui = await page(active);
  assert.match(ui.get('imuCalibrationSaved').textContent, /尚未记录安装偏移/);
  ui.state.board = board({accel_age_ms:101});
  await ui.poll();
  await ui.click('imuSaveAcceleration');
  assert.equal(ui.posts().length, 0);
  ui.state.board = board();
  await ui.poll();
  ui.state.post = async () => response({...active, error:'芯片确认超时'}, 503);
  await ui.click('imuSaveAcceleration');
  assert.match(ui.get('imuCalibrationResult').textContent, /保存到芯片失败：芯片确认超时/);
  assert.equal(ui.get('imuSaveAcceleration').disabled, false);
  ui.state.post = async () => response(status());
  await ui.click('imuSaveAcceleration');
  assert.match(ui.get('imuCalibrationResult').textContent, /芯片未确认保存/);
  assert.doesNotMatch(ui.get('imuAccelerationProgress').textContent, /芯片已确认保存/);
});

test('fresh accelerometer and gyro data enable chip calibration', async () => {
  const ui = await page(status({acceleration_active:true}));
  for (const sample of [{accel_age_ms:101}, {accel_age_ms:null}, {gyro_age_ms:101}, {gyro_age_ms:undefined}]) {
    ui.state.board = board(sample);
    await ui.poll();
    assert.equal(ui.get('imuStartAcceleration').disabled, true);
    assert.equal(ui.get('imuCaptureAcceleration').disabled, true);
    assert.equal(ui.get('imuRecordOffset').disabled, false);
    await ui.click('imuCaptureAcceleration');
    assert.equal(ui.posts().length, 0);
  }
  ui.state.board = board({tilt:null});
  await ui.poll();
  assert.equal(ui.get('imuLiveTilt').textContent, '实时机身姿态 · 俯仰 —° · 横滚 —°');
  assert.equal(ui.get('imuCaptureAcceleration').disabled, false);
});

test('older APIs cannot trigger chip calibration', async () => {
  const ui = await page({supported:true, calibration:saved(0, 0)});
  assert.equal(ui.get('imuStartAcceleration').disabled, true);
  assert.equal(ui.get('imuCaptureAcceleration').disabled, true);
  assert.equal(ui.get('imuSaveAcceleration').disabled, true);
  assert.equal(ui.get('imuRecordOffset').disabled, false);
  await ui.click('imuStartAcceleration');
  assert.equal(ui.posts().length, 0);
});

test('failed POST preserves displayed calibration and restores recording button', async () => {
  const ui = await page();
  const before = ui.get('imuCalibrationSaved').textContent;
  ui.state.post = async () => response({error:'姿态变化超过 1°'}, 409);
  await ui.click();
  assert.equal(ui.get('imuCalibrationSaved').textContent, before);
  assert.match(ui.get('imuCalibrationResult').textContent, /记录偏移失败：姿态变化超过 1°/);
  assert.equal(ui.get('imuRecordOffset').disabled, false);
});

test('stale samples, offline polling and disabled board prevent recording', async () => {
  const ui = await page();
  for (const bno of [{age_ms:101}, {status:'stale'}, {age_ms:null}]) {
    ui.state.board = board(bno);
    await ui.poll();
    assert.equal(ui.get('imuRecordOffset').disabled, true);
    assert.equal(ui.get('imuStartAcceleration').disabled, true);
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
  assert.equal(ui.get('imuStartAcceleration').disabled, true);
  assert.match(ui.get('imuLiveTilt').textContent, /俯仰 —° · 横滚 —°/);
  assert.match(ui.get('boardConnection').textContent, /连接中断/);
  ui.state.boardError = null;
  ui.state.board = board();
  await ui.poll();
  assert.equal(ui.get('imuRecordOffset').disabled, false);
  ui.state.board = {enabled:false};
  await ui.poll();
  assert.equal(ui.get('imuRecordOffset').disabled, true);
  assert.equal(ui.get('imuStartAcceleration').disabled, true);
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
