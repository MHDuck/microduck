'use strict';
// Run after installing the debug APK. This test restarts only its emulator app.
// It never opens RTC or sends robot RPC: 10.0.2.2 is the emulator's host alias.
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const http = require('node:http');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const adb = process.env.ADB || 'D:/Android/SDK/platform-tools/adb.exe';
const device = process.env.ANDROID_SERIAL || 'emulator-5554';
const HOST = '10.0.2.2';
const PACKAGE = 'cn.microduck.controller';
const offlineSpeech = process.env.DUCK_TEST_OFFLINE_SPEECH === '1';
const audioPicker = process.env.DUCK_TEST_AUDIO_PICKER === '1';
const espdlPicker = process.env.DUCK_TEST_MODEL_PICKER === 'espdl';
const modelPicker = espdlPicker || process.env.DUCK_TEST_MODEL_PICKER === '1';
const HTML = '<!doctype html><title>Local network test</title><script>const SERVED_PORT = Number("8443"); const SERVED_API = Number("19");</script>';
assert(/^emulator-[0-9]+$/.test(device), 'This test accepts emulator-* serials only');
assert(!process.env.DUCK_READONLY_HOST || process.env.DUCK_READONLY_HOST === HOST,
  'Remove DUCK_READONLY_HOST: this test may only contact 10.0.2.2');
assert.equal(process.argv.length, 2, 'This test takes no target or port arguments');

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
function shell(...args) {
  return execFileSync(adb, ['-s', device, ...args], { encoding: 'utf8', timeout: 15000 }).trim();
}
async function until(check, message, timeout = 15000) {
  const deadline = Date.now() + timeout;
  do {
    if (await check()) return;
    await sleep(200);
  } while (Date.now() < deadline);
  throw new Error(message);
}

let server, socket, forwardPort, wifiTouched = false, probeInstalled = false, microphoneGranted = false;
let pickerFile, pickerRemote, pickerDump;
let nextId = 0, requests = 0;
let audioSupported = true;
const audioRequests = [];
const modelRequests = [];
const pending = new Map();
const violations = [];
function cdp(method, params = {}) {
  assert(socket && socket.readyState === WebSocket.OPEN, 'App debugging connection is unavailable');
  const id = ++nextId;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { pending.delete(id); reject(new Error(`CDP timeout: ${method}`)); }, 30000);
    pending.set(id, { resolve, reject, timer });
    try { socket.send(JSON.stringify({ id, method, params })); }
    catch (error) { clearTimeout(timer); pending.delete(id); reject(error); }
  });
}
async function evaluate(expression) {
  const result = await cdp('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
  assert(!result.exceptionDetails, result.exceptionDetails?.exception?.description || 'WebView evaluation failed');
  return result.result.value;
}
function probe(op, args = {}, timeout = 22000) {
  return evaluate(`nativeProbe(${JSON.stringify(op)},${JSON.stringify(args)},${timeout})`);
}
async function assertOffline() {
  assert.notEqual(await evaluate(`document.getElementById('connectionLabel').textContent`), '已连接',
    'Native discovery alone must never mark the UI connected');
  assert.deepEqual(await evaluate('window.__networkTest.violations'), [], 'Unexpected app network/control operation');
}
function assertRoute(result) {
  assert.equal(result.mode, 'web');
  assert.equal(result.host, HOST);
  assert.equal(result.signallingPort, 8443);
  assert.equal(result.network?.transport, 'wifi', 'Run this regression with emulator Wi-Fi connected and without a VPN');
  assert.equal(result.network.target, HOST);
  assert.equal(typeof result.network.ssid, 'string', 'Unknown/redacted SSID must be an empty string');
  assert.match(result.network.ip4, /^(?:[0-9]{1,3}\.){3}[0-9]{1,3}$/, 'Wi-Fi diagnosis must include its IPv4 address');
  assert(!Object.hasOwn(result, 'token'), 'Web discovery must not create a service token');
}
async function closeServer() {
  if (!server) return;
  const current = server; server = null;
  if (!current.listening) return;
  await new Promise((resolve, reject) => {
    current.close(error => error ? reject(error) : resolve());
    current.closeAllConnections();
  });
}

function pcmFixture() {
  const rate = 16000, frames = 4000, wav = Buffer.alloc(44 + frames * 2);
  wav.write('RIFF'); wav.writeUInt32LE(wav.length - 8, 4); wav.write('WAVEfmt ', 8);
  wav.writeUInt32LE(16, 16); wav.writeUInt16LE(1, 20); wav.writeUInt16LE(1, 22);
  wav.writeUInt32LE(rate, 24); wav.writeUInt32LE(rate * 2, 28);
  wav.writeUInt16LE(2, 32); wav.writeUInt16LE(16, 34);
  wav.write('data', 36); wav.writeUInt32LE(frames * 2, 40);
  for (let frame = 0; frame < frames; frame++) wav.writeInt16LE(Math.round(2000 * Math.sin(frame * Math.PI / 20)), 44 + frame * 2);
  return wav;
}
function pickerXml() {
  shell('shell', 'uiautomator', 'dump', pickerDump);
  return shell('shell', 'cat', pickerDump);
}
function tapNode(xml, matches) {
  const node = (xml.match(/<node\b[^>]*>/g) || []).find(matches);
  if (!node) return false;
  assert(!node.includes('enabled="false"'), 'Picker entry is disabled: ' + node);
  const bounds = node.match(/bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"/);
  assert(bounds, 'Picker node has no tappable bounds');
  console.log('PICKER:', node.match(/text="[^"]*"/)[0], node.match(/content-desc="[^"]*"/)[0], bounds[0]);
  shell('shell', 'input', 'tap', String(Math.round((Number(bounds[1]) + Number(bounds[3])) / 2)), String(Math.round((Number(bounds[2]) + Number(bounds[4])) / 2)));
  return true;
}
async function chooseFixture(name) {
  let xml = pickerXml();
  if (tapNode(xml, node => /content-desc="List view"/.test(node))) { await sleep(250); xml = pickerXml(); }
  if (!xml.includes(`text="${name}"`)) {
    assert(tapNode(xml, node => /content-desc="(?:Show roots|显示根目录|打开抽屉|Show navigation drawer)"/.test(node)), 'DocumentsUI navigation drawer not found: ' + xml);
    await sleep(300); xml = pickerXml();
    assert(tapNode(xml, node => /text="(?:Downloads|下载内容|下载)"/.test(node)), 'Downloads location not found: ' + xml);
    await sleep(400); xml = pickerXml();
  }
  // Search isolates our generated file from older Downloads fixtures and keyboard focus.
  assert(tapNode(xml, node => /content-desc="Search"/.test(node)), 'DocumentsUI search is unavailable');
  shell('shell', 'input', 'text', name);
  shell('shell', 'input', 'keyevent', '66');
  await sleep(400); xml = pickerXml();
  const titles = (xml.match(/<node\b[^>]*>/g) || []).filter(node => node.includes('resource-id="android:id/title"'));
  assert(titles.length > 0 && titles.every(node => node.includes(`text="${name}"`)),
    'Search must isolate only the generated fixture: ' + titles.map(node => node.match(/text="[^"]*"/)[0]).join(', '));
  assert(tapNode(xml, node => node.includes(`text="${name}"`) && node.includes('resource-id="android:id/title"')), 'Searched fixture not found');
  shell('shell', 'input', 'keyevent', '66');
}
async function pickerCases(extension, fixture) {
  const name = `duck-picker-${Date.now()}.${extension}`;
  pickerFile = path.join(os.tmpdir(), name);
  pickerRemote = `/sdcard/Download/${name}`;
  // Keep hierarchy dumps outside Downloads: creating a visible XML there reorders file rows.
  pickerDump = `/data/local/tmp/${name}.xml`;
  fs.writeFileSync(pickerFile, fixture);
  shell('push', pickerFile, pickerRemote);
  shell('shell', 'am', 'broadcast', '-a', 'android.intent.action.MEDIA_SCANNER_SCAN_FILE', '-d', `file://${pickerRemote}`);
  await sleep(500);
  const begin = async () => {
    const target = modelPicker ? { kind: 'model', slot: 'roller', training: 'test', modelPin: '021234' } : { kind: 'audio', tag: 'greet' };
    await evaluate(`window.__pickerProbe = nativeProbe('pickUpload',${JSON.stringify(target)},90000).then(result=>({result}),error=>({error:error.message}));true`);
    await until(() => /documentsui/i.test(shell('shell', 'dumpsys', 'activity', 'activities').split('\n').filter(line => /ResumedActivity|topResumedActivity/.test(line)).join('\n')),
      'Android document picker did not open');
  };
  const uploads = modelPicker ? modelRequests : audioRequests, before = uploads.length;
  await begin(); await chooseFixture(name);
  await until(() => shell('shell', 'dumpsys', 'activity', 'activities').split('\n').filter(line => /ResumedActivity|topResumedActivity/.test(line)).join('\n').includes(PACKAGE),
    'Selecting the fixture did not return from DocumentsUI to APP');
  const selected = await evaluate('window.__pickerProbe');
  assert(!selected.error, 'Native picker upload failed: ' + selected.error);
  assert.equal(uploads.length, before + 1, 'Selecting a document must send exactly one upload');
  const actual = uploads.at(-1);
  assert.equal(actual.method, 'POST'); assert.equal(actual.path, modelPicker ? '/api/models' : '/api/audio');
  assert.equal(actual.body.name, name);
  if (modelPicker) {
    assert.equal(actual.body.slot, 'roller'); assert.equal(actual.pin, '021234');
    assert.deepEqual(actual.body.contract, { obs: 61, actions: 14, training: 'test' });
  } else assert.equal(actual.body.tag, 'greet');
  assert.equal(actual.authorization, undefined);
  assert.deepEqual(Buffer.from(actual.body.data_base64, 'base64'), fixture);
  const active = shell('shell', 'dumpsys', 'activity', 'activities').split('\n').filter(line => /ResumedActivity|topResumedActivity/.test(line)).join('\n');
  assert(active.includes(PACKAGE) && !/assistant|recognition|documentsui/i.test(active), 'File selection must return to APP, not a speech assistant');
  console.log(`PASS: Android DocumentsUI selected ${name} and uploaded ${fixture.length} verified bytes to fake 8080.`);

  await begin(); await probe('disconnect'); await chooseFixture(name);
  const cancelled = await evaluate('window.__pickerProbe');
  assert.match(cancelled.error, /连接|切换|取消/);
  assert.equal(uploads.length, before + 1, 'Disconnect during system picker must prevent a late upload');
  await probe('login', { mode: 'web', host: HOST });
  console.log('PASS: disconnect while the system picker is open cancels the old target; selecting the file later sends no POST.');
}

const installProbe = `(() => {
  const originalNative = window.DuckNative;
  const originalResult = window.duckNativeResult;
  const originalEvent = window.duckNativeEvent;
  const originalProbe = window.nativeProbe;
  const OriginalSocket = window.WebSocket, OriginalRTC = window.RTCPeerConnection;
  const waiting = new Map(); let serial = 0;
  window.__networkTest = { violations: [], events: [], operations: [] };
  function fail(kind) { window.__networkTest.violations.push(kind); return new Error('Network regression blocked ' + kind); }
  window.WebSocket = class { constructor() { throw fail('WebSocket'); } };
  window.RTCPeerConnection = class { constructor() { throw fail('RTC'); } };
  window.duckNativeResult = message => {
    const value = typeof message === 'string' ? JSON.parse(message) : message;
    const entry = waiting.get(value.id);
    if (!entry) return originalResult(message);
    waiting.delete(value.id); clearTimeout(entry.timer);
    if (value.error) entry.reject(new Error(typeof value.error === 'string' ? value.error : value.error.message));
    else entry.resolve(value.result);
  };
  window.duckNativeEvent = message => {
    const value = typeof message === 'string' ? JSON.parse(message) : message;
    window.__networkTest.events.push({ type: value.type, host: value.host, reason: value.reason, session: value.session, state: value.state });
    if (originalEvent) originalEvent(message);
  };
  const guarded = { send(text) {
    const value = JSON.parse(text);
    const permitted = ['wifiInfo', 'phoneSpeechInfo', 'disconnect', 'releaseNetwork', 'appInfo', 'loadSettings'].includes(value.op)
      || value.op === 'request' && value.audioLibrary === true
      || value.op === 'request' && value.modelLibrary === true
      || ${audioPicker} && value.op === 'pickUpload' && value.kind === 'audio' && value.tag === 'greet'
        && Object.keys(value).every(key => ['id', 'op', 'kind', 'tag'].includes(key))
      || ${modelPicker} && value.op === 'pickUpload' && value.kind === 'model' && value.slot === 'roller'
        && Object.keys(value).every(key => ['id','op','kind','slot','training','modelPin'].includes(key))
      || ${offlineSpeech} && ['phoneSpeechStart', 'phoneSpeechFinish', 'phoneSpeechCancel'].includes(value.op)
      || value.op === 'login' && value.mode === 'web' && value.host === '${HOST}'
        && Object.keys(value).every(key => ['id', 'op', 'mode', 'host'].includes(key));
    // Startup scanning is irrelevant and must not open a Bluetooth permission dialog.
    if (value.op === 'scan') {
      queueMicrotask(() => window.duckNativeResult({ id: value.id, result: { devices: [] } })); return;
    }
    if (!permitted) {
      const error = fail('native:' + value.op);
      queueMicrotask(() => window.duckNativeResult({ id: value.id, error: error.message })); return;
    }
    window.__networkTest.operations.push(value.op);
    originalNative.send(text);
  } };
  window.DuckNative = guarded;
  if (window.DuckNative !== guarded) throw new Error('Cannot guard the native bridge');
  window.nativeProbe = (op, args = {}, timeout = 22000) => new Promise((resolve, reject) => {
    const id = 'network-test-' + (++serial);
    const timer = setTimeout(() => { waiting.delete(id); reject(new Error('Native probe timed out: ' + op)); }, timeout);
    waiting.set(id, { resolve, reject, timer });
    guarded.send(JSON.stringify({ id, op, ...args }));
  });
  window.__restoreNetworkTest = () => {
    for (const item of waiting.values()) { clearTimeout(item.timer); item.reject(new Error('Network test ended')); }
    waiting.clear();
    window.DuckNative = originalNative; window.duckNativeResult = originalResult; window.duckNativeEvent = originalEvent;
    window.WebSocket = OriginalSocket; window.RTCPeerConnection = OriginalRTC; window.nativeProbe = originalProbe;
    delete window.__networkTest; delete window.__restoreNetworkTest;
  };
  return true;
})()`;

(async () => {
  let failed = false;
  try {
    assert.equal(shell('shell', 'getprop', 'ro.kernel.qemu'), '1', 'Refuse a device that is not an Android emulator');
    if ((audioPicker || modelPicker) && /documentsui/i.test(shell('shell', 'dumpsys', 'activity', 'activities').split('\n').filter(line => /ResumedActivity|topResumedActivity/.test(line)).join('\n'))) {
      shell('shell', 'input', 'keyevent', '4');
    }
    // An existing session could otherwise make disconnect release an old target.
    shell('shell', 'am', 'force-stop', PACKAGE);
    shell('shell', 'am', 'start', '-W', '-n', `${PACKAGE}/.MainActivity`);
    server = http.createServer((request, response) => {
      if (request.url.startsWith('/api/models')) {
        let data = '';
        request.on('data', chunk => { data += chunk; });
        request.on('end', () => {
          modelRequests.push({ method: request.method, path: request.url, pin: request.headers['x-duck-pin'],
            authorization: request.headers.authorization, body: data ? JSON.parse(data) : null });
          response.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
          response.end(JSON.stringify({ ok: true, models_manage: true, training: 'test', items: [], slots: {} }));
        });
        return;
      }
      if (request.url.startsWith('/api/audio')) {
        let data = '';
        request.on('data', chunk => { data += chunk; });
        request.on('end', () => {
          audioRequests.push({ method: request.method, path: request.url, body: data ? JSON.parse(data) : null, authorization: request.headers.authorization });
          response.writeHead(audioSupported ? 200 : 404, { 'Content-Type': 'application/json', Connection: 'close' });
          response.end(JSON.stringify(audioSupported ? { items: [], tags: ['greet'], overrides: {}, uploads: true } : { error: 'not found' }));
        });
        return;
      }
      if (request.method !== 'GET' || request.url !== '/') {
        violations.push('Unexpected request to fake 8080'); response.writeHead(405); response.end(); return;
      }
      requests++;
      response.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Content-Length': Buffer.byteLength(HTML), Connection: 'close' });
      response.end(HTML);
    });
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      // EADDRINUSE is a failure; never borrow an existing service on this port.
      server.listen(8080, '0.0.0.0', resolve);
    });
    let pid;
    await until(() => {
      try { pid = shell('shell', 'pidof', PACKAGE); } catch { return false; }
      return /^[0-9]+$/.test(pid);
    }, 'The installed app did not start');
    forwardPort = shell('forward', 'tcp:0', `localabstract:webview_devtools_remote_${pid}`);
    assert(/^[0-9]+$/.test(forwardPort), 'ADB did not allocate a local debugging port');
    let page;
    await until(async () => {
      const response = await fetch(`http://127.0.0.1:${forwardPort}/json`, { signal: AbortSignal.timeout(2000) }).catch(() => null);
      if (!response?.ok) return false;
      const pages = await response.json();
      // loadDataWithBaseURL can expose about:blank; this socket belongs only to our fresh APK PID.
      page = pages.find(item => item.url?.includes('app.microduck.local')) || pages.find(item => item.type === 'page');
      return Boolean(page?.webSocketDebuggerUrl);
    }, 'Debug APK WebView not found');
    const debugUrl = new URL(page.webSocketDebuggerUrl);
    assert(['localhost', '127.0.0.1'].includes(debugUrl.hostname) && debugUrl.port === forwardPort,
      'Debug connection must stay on the allocated localhost port');
    socket = new WebSocket(debugUrl);
    socket.onmessage = event => {
      const message = JSON.parse(event.data), entry = pending.get(message.id);
      if (!entry) return;
      pending.delete(message.id); clearTimeout(entry.timer);
      message.error ? entry.reject(new Error(message.error.message)) : entry.resolve(message.result);
    };
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('Debug WebSocket did not open')), 10000);
      socket.onopen = () => { clearTimeout(timer); resolve(); };
      socket.onerror = () => { clearTimeout(timer); reject(new Error('Debug WebSocket failed')); };
    });
    await until(async () => evaluate(`!!(window.DuckNative && window.duckNativeResult && document.getElementById('connectionLabel'))`),
      'Native bridge not ready');
    assert.notEqual(await evaluate(`document.getElementById('connectionLabel').textContent`), '已连接');
    await evaluate(installProbe); probeInstalled = true;
    const active = shell('shell', 'dumpsys', 'activity', 'activities').split('\n').filter(line => /ResumedActivity|topResumedActivity/.test(line)).join('\n');
    assert(active.includes(PACKAGE) && !/permissioncontroller|grantpermissions/i.test(active),
      'Dismiss any pre-existing Android permission dialog and return to the app before running');

    const wifi = await probe('wifiInfo', {}, 4000);
    assert.equal(typeof wifi.ssid, 'string'); assert.equal(typeof wifi.ip4, 'string');
    assert.equal(wifi.connected, true, 'Connect the emulator Wi-Fi before running this regression');
    assert.equal(typeof wifi.transport, 'string');
    const afterInfo = shell('shell', 'dumpsys', 'activity', 'activities').split('\n').filter(line => /ResumedActivity|topResumedActivity/.test(line)).join('\n');
    assert(afterInfo.includes(PACKAGE) && !/permissioncontroller|grantpermissions/i.test(afterInfo), 'wifiInfo opened a permission dialog');

    const speech = await probe('phoneSpeechInfo', {}, 4000);
    assert.equal(typeof speech.available, 'boolean'); assert.equal(typeof speech.onDevice, 'boolean');
    assert.equal(await evaluate('window.DuckPhoneVoice.commands.length'), 30);
    assert.equal(await evaluate('Boolean(document.getElementById("quickStandUp") && document.getElementById("quickShutdown"))'), true);
    assert.equal(await evaluate('document.getElementById("phoneSpeak").disabled'), true, 'Phone commands require a verified control connection');
    const afterSpeechInfo = shell('shell', 'dumpsys', 'activity', 'activities').split('\n').filter(line => /ResumedActivity|topResumedActivity/.test(line)).join('\n');
    assert(afterSpeechInfo.includes(PACKAGE) && !/permissioncontroller|grantpermissions/i.test(afterSpeechInfo), 'Speech capability discovery must not request the microphone');

    const discovered = await probe('login', { mode: 'web', host: HOST });
    const models = await probe('request', { method: 'GET', path: '/api/models', modelLibrary: true });
    assert.equal(models.models_manage, true);
    const id = '0123456789abcdef01234567';
    await probe('request', { method: 'POST', path: '/api/models/apply', body: { id, slot: 'roller' }, modelLibrary: true, modelPin: '021234' });
    await probe('request', { method: 'DELETE', path: '/api/models/' + id, modelLibrary: true });
    assert.deepEqual(modelRequests.map(r => [r.method, r.path, r.pin]), [
      ['GET', '/api/models', undefined], ['POST', '/api/models/apply', '021234'], ['DELETE', '/api/models/' + id, '000000']]);
    assert.deepEqual(modelRequests[1].body, { id, slot: 'roller' });
    assert(modelRequests.every(r => !r.authorization));
    await assert.rejects(probe('request', { method: 'POST', path: '/api/control', modelLibrary: true }), /模型库接口无效/);
    assert.equal(modelRequests.length, 3);
    console.log('PASS: installed APK restricts model writes to the 8080 model library and sends the correct PIN only on writes.');
    const library = await probe('request', { method: 'GET', path: '/api/audio', audioLibrary: true });
    assert.equal(library.uploads, true, 'Native audio library must use fake 8080 without an 8081 token');
    const upload = { name: 'test.wav', data_base64: 'dGVzdA==', tag: 'greet' };
    await probe('request', { method: 'POST', path: '/api/audio', body: upload, audioLibrary: true });
    await probe('request', { method: 'DELETE', path: '/api/audio/overrides/greet', audioLibrary: true });
    assert.deepEqual(audioRequests.map(r => [r.method, r.path]), [['GET', '/api/audio'], ['POST', '/api/audio'], ['DELETE', '/api/audio/overrides/greet']]);
    assert.deepEqual(audioRequests[1].body, upload);
    assert(audioRequests.every(r => !r.authorization), 'Do not leak companion tokens to the web audio API');
    await assert.rejects(probe('request', { method: 'POST', path: '/api/control', body: { kind: 'enable' }, audioLibrary: true }), /音频库接口无效/);
    assert.equal(audioRequests.length, 3, 'Invalid audio library paths must never reach HTTP');
    audioSupported = false;
    const oldFirmware = await probe('request', { method: 'GET', path: '/api/audio', audioLibrary: true });
    assert.equal(oldFirmware.supported, false);
    assert.match(oldFirmware.error, /新版板端/);
    audioSupported = true;
    console.log('PASS: installed native audio bridge uses 8080, preserves replacement JSON, restricts paths, and detects old firmware.');
    assertRoute(discovered); assert.equal(discovered.apiVersion, 19);
    assert(!discovered.discoveryWarning, 'Fake 8080 must be discovered normally');
    assert(requests > 0, 'APK did not read this test\'s own HTTP fixture');
    await assertOffline();
    if (espdlPicker) await pickerCases('ESPDL', Buffer.from([0, 1, 127, 128, 255]));
    else if (modelPicker) await pickerCases('onnx', fs.readFileSync(path.resolve(__dirname, '../../policies/rollerswalk_v1.18.onnx')));
    else if (audioPicker) await pickerCases('wav', pcmFixture());
    if (offlineSpeech) {
      assert.equal(speech.engine, 'vosk'); assert.equal(speech.available, true); assert.equal(speech.onDevice, true);
      const priorPermission = shell('shell', 'dumpsys', 'package', PACKAGE);
      microphoneGranted = !/android.permission.RECORD_AUDIO: granted=true/.test(priorPermission);
      shell('shell', 'pm', 'grant', PACKAGE, 'android.permission.RECORD_AUDIO');
      await evaluate(`window.__speechProbe = nativeProbe('phoneSpeechStart', {session:'offline-test-first',language:'zh'}, 90000).then(result=>({result}),error=>({error:error.message})); true`);
      await until(async () => evaluate(`window.__networkTest.events.some(e=>e.type==='phoneSpeech'&&e.session==='offline-test-first'&&e.state==='listening')`),
        'Embedded model or AudioRecord did not start', 70000);
      const activeSpeech = shell('shell', 'dumpsys', 'activity', 'activities').split('\n').filter(line=>/ResumedActivity|topResumedActivity/.test(line)).join('\n');
      assert(activeSpeech.includes(PACKAGE) && !/assistant|recognition|permissioncontroller/i.test(activeSpeech), 'Recognition left the APP');
      assert.equal((await probe('phoneSpeechInfo')).readyLanguage, 'zh', 'Real Chinese native model was not loaded');
      await probe('phoneSpeechCancel', {session:'offline-test-first',language:'zh'});
      assert.match((await evaluate('window.__speechProbe')).error, /取消/);
      await evaluate(`window.__speechSettled=false;window.__speechProbe = nativeProbe('phoneSpeechStart', {session:'offline-test-release',language:'en'}, 120000).then(result=>{window.__speechSettled=true;return {result}},error=>{window.__speechSettled=true;return {error:error.message}}); true`);
      await until(async () => evaluate(`window.__networkTest.events.some(e=>e.type==='phoneSpeech'&&e.session==='offline-test-release'&&e.state==='listening')`),
        'Embedded English model did not start', 70000);
      assert.equal((await probe('phoneSpeechInfo')).readyLanguage, 'en');
      await sleep(350);
      assert.equal(await evaluate('window.__speechSettled'), false, 'Holding the button must not finish recognition');
      assert.equal((await probe('phoneSpeechFinish', {session:'offline-test-release'})).finished, true);
      const silentResult = await evaluate('window.__speechProbe');
      assert.match(silentResult.error, /没有听清|未录到|没有录到|未识别|未听清/, 'Silent emulator recording must not produce an executable phrase');
      await evaluate(`window.__speechProbe = nativeProbe('phoneSpeechStart', {session:'offline-test-background',language:'en'}, 90000).then(result=>({result}),error=>({error:error.message})); true`);
      await until(async () => evaluate(`window.__networkTest.events.some(e=>e.type==='phoneSpeech'&&e.session==='offline-test-background'&&e.state==='listening')`),
        'Cached model could not restart recognition', 70000);
      shell('shell', 'input', 'keyevent', '3');
      assert.match((await evaluate('window.__speechProbe')).error, /后台|取消/);
      shell('shell', 'am', 'start', '-W', '-n', `${PACKAGE}/.MainActivity`);
      console.log('PASS: actual embedded Chinese/English models loaded, holding records without a final result, release decodes silence, cancellation and background release stay inside APP without a system assistant.');
    }
    assert.equal((await probe('disconnect')).ok, true);

    await closeServer();
    const fallback = await probe('login', { mode: 'web', host: HOST });
    assertRoute(fallback);
    assert.equal(typeof fallback.discoveryWarning, 'string');
    assert(fallback.discoveryWarning.includes(HOST) && fallback.discoveryWarning.includes('8080'),
      'Fallback must retain target-specific discovery diagnostics');
    await assertOffline();

    const beforeLoss = await evaluate(`window.__networkTest.events.filter(event => event.type === 'networkLost').length`);
    wifiTouched = true;
    shell('shell', 'svc', 'wifi', 'disable');
    await until(async () => (await evaluate(`window.__networkTest.events.filter(event => event.type === 'networkLost').length`)) > beforeLoss,
      'The active Wi-Fi lease did not report networkLost');
    const lost = await evaluate(`window.__networkTest.events.filter(event => event.type === 'networkLost').slice(-1)[0]`);
    assert.equal(lost.host, HOST); assert.equal(typeof lost.reason, 'string');
    assert(lost.reason.length > 0, 'Network loss must explain the failed route');
    await assertOffline();
    assert.deepEqual(violations, []);
    console.log('PASS: installed APK voice capability bridge, 30 bilingual commands and shortcuts; emulator Wi-Fi discovery/diagnostics, permission-free info, disconnect, 8080 fallback and networkLost; UI stayed offline and no robot RPC was sent.');
  } catch (error) {
    failed = true; console.error(`FAIL: ${error.stack}`); process.exitCode = 1;
  } finally {
    const cleanupErrors = [];
    async function cleanup(label, action) {
      try { await action(); } catch { cleanupErrors.push(label); }
    }
    if (audioPicker || modelPicker) await cleanup('dismiss test document picker', () => {
      const active = shell('shell', 'dumpsys', 'activity', 'activities').split('\n').filter(line => /ResumedActivity|topResumedActivity/.test(line)).join('\n');
      if (/documentsui/i.test(active)) shell('shell', 'input', 'keyevent', '4');
    });
    if (probeInstalled && socket?.readyState === WebSocket.OPEN) {
      await cleanup('native disconnect', () => probe('disconnect', {}, 4000));
      await cleanup('restore WebView hooks', () => evaluate('window.__restoreNetworkTest()'));
    }
    if (wifiTouched) await cleanup('restore emulator Wi-Fi', () => shell('shell', 'svc', 'wifi', 'enable'));
    if (microphoneGranted) await cleanup('restore emulator microphone permission', () => shell('shell', 'pm', 'revoke', PACKAGE, 'android.permission.RECORD_AUDIO'));
    for (const item of pending.values()) { clearTimeout(item.timer); item.reject(new Error('Network test ended')); }
    pending.clear();
    if (socket) await cleanup('close debugger socket', () => socket.close());
    if (forwardPort) await cleanup('remove test ADB forward', () => shell('forward', '--remove', `tcp:${forwardPort}`));
    if (server) await cleanup('close fake HTTP server', closeServer);
    if (pickerRemote) await cleanup('remove emulator picker fixture', () => shell('shell', 'rm', '-f', pickerRemote, pickerDump));
    if (pickerFile) await cleanup('remove local picker fixture', () => fs.unlinkSync(pickerFile));
    if (cleanupErrors.length) {
      console.error(`Cleanup incomplete: ${cleanupErrors.join(', ')}. No physical network was changed.`);
      process.exitCode = 1;
    } else if (!failed) console.log('Cleanup complete: emulator Wi-Fi enabled, native session disconnected, test forward and fake server removed.');
  }
})();
