// Node-only console regression: fake HTTP, no robot, camera, microphone or motion.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '../mediad/webclient/index.html'), 'utf8');
const source = html.match(/<script id="hardware-diagnostics-script">([\s\S]*?)<\/script>/)[1];
const flush = () => new Promise(resolve => setImmediate(resolve));
function good() {
  return {robot:{available:true, diagnostics_supported:true, diagnostics:[]},
    media:{diagnostics:[], camera:{present:true}, microphone:{present:true}, pipeline:{state:'running'}}};
}
function diagnostic(device, message, severity='error') { return {device, message, severity, code:device}; }
async function page(data=good()) {
  const elements = new Map(), timers = new Map(), requests = [];
  let counter = 0;
  const state = {data, error:null, status:200};
  function element() {
    const classes = new Set();
    return {textContent:'', className:'', children:[], classList:{
      add:value => classes.add(value), remove:value => classes.delete(value), contains:value => classes.has(value),
    }, replaceChildren(...nodes) { this.children = nodes; }};
  }
  function el(id) { if (!elements.has(id)) elements.set(id, element()); return elements.get(id); }
  vm.runInNewContext(source, {document:{getElementById:el, createElement:element}, AbortController, Date,
    setTimeout(fn, ms) { timers.set(++counter, {fn, ms}); return counter; },
    clearTimeout(id) { timers.delete(id); },
    fetch:async (url, options) => {
      requests.push({url, options});
      if (state.error) throw state.error;
      return {ok:state.status === 200, status:state.status, json:async () => state.data};
    },
  });
  await flush();
  return {state, el, requests, async poll() {
    const [id, timer] = [...timers.entries()].find(([, t]) => t.ms === 2000);
    timers.delete(id); await timer.fn(); await flush();
  }};
}

test('all six hardware fault types are visible without a video/control connection', async () => {
  const data = good();
  data.robot.diagnostics = [diagnostic('imu','IMU 频率严重不足：24.8 / 50 Hz','warning'),
    diagnostic('imu','IMU 无有效数据，可能已断开'), diagnostic('servo','20 号舵机无有效回读'),
    diagnostic('servo','31 号舵机实测角度超出行程')];
  data.media.diagnostics = [diagnostic('camera','相机未接入'), diagnostic('microphone','MIC 采集设备未接入')];
  data.media.camera.present = data.media.microphone.present = false;
  const ui = await page(data);
  assert.equal(ui.el('hardware-list').children.length, 6);
  assert.equal(ui.el('hardware-summary').textContent, '5 项故障 · 1 项告警');
  assert.match(ui.el('hardware-devices').textContent, /MIC：未识别到设备/);
  assert.deepEqual(ui.requests.map(r => r.url), ['/api/diagnostics']);
  assert.equal(ui.requests[0].options.cache, 'no-store');
  assert.equal(ui.requests[0].options.method, undefined); // fetch's default is read-only GET.
});

test('recovery removes old alarms and unknown devices never report healthy', async () => {
  const data = good(); data.robot.diagnostics = [diagnostic('imu','IMU 已断开')];
  const ui = await page(data);
  ui.state.data = good(); await ui.poll();
  assert.equal(ui.el('hardware-list').children.length, 0);
  assert.equal(ui.el('hardware-summary').textContent, '当前未发现硬件异常');
  ui.state.data.media.microphone.present = null; await ui.poll();
  assert.equal(ui.el('hardware-summary').textContent, '部分设备状态待确认');
});

test('failed or malformed refresh marks old alarms stale and valid recovery clears it', async () => {
  const data = good(); data.robot.diagnostics = [diagnostic('servo','20 号舵机无应答')];
  const ui = await page(data);
  ui.state.error = new Error('网络连接中断'); await ui.poll();
  assert.match(ui.el('hardware-summary').textContent, /已过期/);
  assert.match(ui.el('hardware-list').children[0].textContent, /20 号/);
  assert.equal(ui.el('hardware-diagnostics').classList.contains('stale'), true);
  ui.state.error = null; ui.state.data = {}; await ui.poll();
  assert.match(ui.el('hardware-updated').textContent, /数据格式无效/);
  ui.state.data = good(); await ui.poll();
  assert.equal(ui.el('hardware-diagnostics').classList.contains('stale'), false);
  assert.equal(ui.el('hardware-list').children.length, 0);
});

test('old web server and old robotd explain missing diagnostics rather than saying healthy', async () => {
  const ui = await page();
  ui.state.status = 404; await ui.poll();
  assert.match(ui.el('hardware-updated').textContent, /尚不支持硬件诊断/);
  ui.state.status = 200; ui.state.data.robot.diagnostics_supported = false; await ui.poll();
  assert.match(ui.el('hardware-list').children[0].textContent, /更新板端程序/);
  ui.state.data.robot.available = false; await ui.poll();
  assert.match(ui.el('hardware-list').children[0].textContent, /服务未连接/);
  assert.doesNotMatch(ui.el('hardware-list').children[0].textContent, /IMU 已断开/);
});

test('diagnostic messages are text, not executable markup', async () => {
  const data = good(); data.media.diagnostics = [diagnostic('camera','<img src=x onerror=alert(1)>')];
  const ui = await page(data);
  assert.match(ui.el('hardware-list').children[0].textContent, /<img/);
  assert.equal(ui.el('hardware-list').children[0].innerHTML, undefined);
});

test('unavailable robot keeps the last fault explicitly unverified until a real recovery', async () => {
  const data = good(); data.robot.diagnostics = [diagnostic('servo','20 号舵机无应答')];
  const ui = await page(data);
  ui.state.data = good();
  ui.state.data.robot = {available:false, diagnostics_supported:false, diagnostics:[]};
  await ui.poll();
  assert.ok(ui.el('hardware-list').children.some(item => /上次异常（当前未能核实）：20 号/.test(item.textContent)));
  ui.state.data = good(); await ui.poll();
  assert.equal(ui.el('hardware-list').children.length, 0);
});

test('a responsive daemon with a stale control snapshot cannot clear the last servo fault', async () => {
  const data = good(); data.robot.diagnostics = [diagnostic('servo','20 号舵机无应答')];
  const ui = await page(data);
  const stale = good();
  stale.robot.diagnostics = [{...diagnostic('hardware','硬件状态未更新，当前连接和故障状态未知','warning'), code:'hardware_stale'}];
  ui.state.data = stale; await ui.poll();
  assert.ok(ui.el('hardware-list').children.some(item => /上次异常（当前未能核实）：20 号/.test(item.textContent)));
  assert.notEqual(ui.el('hardware-summary').className, 'in');
  const first = await page(stale);
  assert.notEqual(first.el('hardware-summary').className, 'in');
  ui.state.data = good(); await ui.poll();
  assert.equal(ui.el('hardware-list').children.length, 0);
});
