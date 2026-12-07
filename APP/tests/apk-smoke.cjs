// Runs only against the explicit local --simulate server and an Android emulator.
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const adb = process.env.ADB || 'D:/Android/SDK/platform-tools/adb.exe';
const device = process.env.ANDROID_SERIAL || 'emulator-5554';
function shell(...args) { return execFileSync(adb, ['-s', device, ...args], {encoding:'utf8'}).trim(); }
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

(async () => {
  assert(device.startsWith('emulator-'), 'This test must never target a real robot or phone');
  let pid = '';
  for (let i = 0; i < 80; i++) {
    try { pid = shell('shell','pidof','cn.microduck.controller'); } catch {}
    if (pid) break;
    await sleep(250);
  }
  assert(pid, 'Start the installed app before running the smoke test');
  shell('forward','tcp:9222',`localabstract:webview_devtools_remote_${pid}`);
  shell('reverse','tcp:8081','tcp:8081');
  let pages = [];
  for (let i = 0; i < 80; i++) {
    try { pages = await (await fetch('http://127.0.0.1:9222/json')).json(); } catch {}
    if (pages[0]) break;
    await sleep(250);
  }
  assert(pages[0], 'No app WebView');
  const socket = new WebSocket(pages[0].webSocketDebuggerUrl);
  await new Promise((resolve,reject) => { socket.onopen = resolve; socket.onerror = reject; });
  let id = 0; const pending = new Map(), exceptions = [];
  socket.onmessage = event => {
    const value = JSON.parse(event.data);
    if (value.method === 'Runtime.exceptionThrown') exceptions.push(value.params.exceptionDetails);
    const waiter = pending.get(value.id);
    if (waiter) { pending.delete(value.id); value.error ? waiter.reject(value.error) : waiter.resolve(value.result); }
  };
  function call(method, params = {}) {
    return new Promise((resolve,reject) => { const serial = ++id; pending.set(serial,{resolve,reject}); socket.send(JSON.stringify({id:serial,method,params})); });
  }
  async function evaluate(expression) {
    const result = await call('Runtime.evaluate', {expression,awaitPromise:true,returnByValue:true});
    assert(!result.exceptionDetails, JSON.stringify(result.exceptionDetails));
    return result.result.value;
  }
  await call('Runtime.enable');
  let ready = false;
  for (let i = 0; i < 80; i++) {
    ready = await evaluate(`!!(window.DuckNative && window.duckNativeResult && document.getElementById('closeDevices'))`);
    if (ready) break;
    await sleep(250);
  }
  assert(ready, 'The app WebView must finish loading before testing the bridge');
  await evaluate(`(() => {
    const old = window.duckNativeResult, waiting = new Map(); let n = 0;
    window.duckNativeResult = message => {
      const item = waiting.get(message.id);
      if (item) { waiting.delete(message.id); message.error ? item.reject(new Error(message.error)) : item.resolve(message.result); }
      else old(message);
    };
    window.nativeProbe = (op,args={}) => new Promise((resolve,reject) => {
      const id = 'test-' + (++n); waiting.set(id,{resolve,reject}); DuckNative.send(JSON.stringify({id,op,...args}));
    });
    document.getElementById('closeDevices').click();
    document.querySelector('[data-tab=settings]').click();
    document.getElementById('hostInput').value = '127.0.0.1';
    if (document.getElementById('devicePin')) throw new Error('BLE must not request a PIN');
    if (document.getElementById('lanAdvanced').open) throw new Error('Advanced service authentication must be collapsed by default');
    document.getElementById('connectionMode').value = 'service';
    document.getElementById('connectionMode').onchange();
    document.getElementById('lanPin').value = '';
    document.getElementById('lanConnect').click();
  })()`);
  for (let i = 0; i < 40; i++) {
    if (await evaluate(`document.getElementById('connectionLabel').textContent === '已连接'`)) break;
    await sleep(250);
  }
  const status = await evaluate(`nativeProbe('request',{method:'GET',path:'/api/status'})`);
  assert.equal(status.simulated, true, 'Refuse to run against real hardware');
  assert.equal(await evaluate(`document.getElementById('connectionLabel').textContent`), '已连接');
  assert.match(status.name, /演示/);
  assert.equal((await evaluate(`nativeProbe('appInfo')`)).version, '0.1.6');
  await evaluate(`nativeProbe('request',{method:'POST',path:'/api/control',body:{kind:'mouth',open:1}})`);
  await evaluate(`nativeProbe('request',{method:'POST',path:'/api/control',body:{kind:'mouth',open:0}})`);
  await evaluate(`nativeProbe('request',{method:'POST',path:'/api/voice',body:{enabled:true}})`);
  await evaluate(`nativeProbe('request',{method:'POST',path:'/api/control',body:{kind:'manual',vx:.1,vy:0,vyaw:0}})`);
  await sleep(80);
  let current = await evaluate(`nativeProbe('request',{method:'GET',path:'/api/status'})`);
  assert.equal(current.voice.enabled, true, 'Joystick must not switch voice off');
  assert.equal(current.control.manual_active, true);
  await evaluate(`nativeProbe('request',{method:'POST',path:'/api/control',body:{kind:'release'}})`);
  current = await evaluate(`nativeProbe('request',{method:'GET',path:'/api/status'})`);
  assert.deepEqual(current.control.velocity, [0,0,0]);
  await evaluate(`nativeProbe('request',{method:'POST',path:'/api/audio/play',body:{tag:'laugh',mouth:false}})`);
  current = await evaluate(`nativeProbe('request',{method:'GET',path:'/api/status'})`);
  assert.equal(current.voice.paused_for_audio, true);
  await evaluate(`nativeProbe('request',{method:'POST',path:'/api/audio/stop',body:{}})`);
  const envelope = await evaluate(`nativeProbe('controlEnvelope',{body:{kind:'stop'}})`);
  assert.equal(envelope.command.kind, 'stop'); assert(Number.isInteger(envelope.command.seq)); assert(envelope.token.length > 20);
  const out = path.resolve(__dirname,'../dist/screenshots'); fs.mkdirSync(out,{recursive:true});
  await sleep(3600); // Let the successful-login toast finish before documenting the layout.
  for (const tab of ['control','features','system','settings']) {
    const values = await evaluate(`(() => { document.querySelector('[data-tab=${tab}]').click(); return {width:innerWidth,scroll:document.documentElement.scrollWidth}; })()`);
    assert(values.scroll <= values.width, `${tab}: horizontal overflow`);
    await sleep(250);
    shell('shell','screencap','-p','/sdcard/duck-smoke.png');
    shell('pull','/sdcard/duck-smoke.png',path.join(out,`${tab}.png`));
  }
  // A background transition must release manual motion while keeping board speech enabled.
  shell('shell','input','keyevent','KEYCODE_HOME'); await sleep(800);
  const session = await (await fetch('http://127.0.0.1:8081/api/session',{method:'POST',headers:{'Content-Type':'application/json'},body:'{"pin":"000000"}'})).json();
  const background = await (await fetch('http://127.0.0.1:8081/api/status',{headers:{Authorization:`Bearer ${session.token}`}})).json();
  assert.equal(background.voice.enabled,true); assert.deepEqual(background.control.velocity,[0,0,0]);
  shell('shell','am','start','-n','cn.microduck.controller/.MainActivity');
  const staleLogin = await evaluate(`(async () => {
    const old = nativeProbe('login',{host:'127.0.0.1',mode:'service'}).then(() => 'accepted', error => error.message);
    await nativeProbe('disconnect');
    return await old;
  })()`);
  assert.match(staleLogin, /连接已切换/, 'Disconnect must invalidate a pending login');
  // The explicit simulated backend records power RPCs; no system operation is executed.
  await evaluate(`nativeProbe('login',{host:'127.0.0.1',mode:'service'})`);
  const invalidPower = await evaluate(`nativeProbe('request',{method:'POST',path:'/api/system/power',body:{action:'restart'}}).then(()=>false,()=>true)`);
  assert.equal(invalidPower, true, 'Native power bridge only accepts reboot/shutdown');
  const power = await evaluate(`nativeProbe('request',{method:'POST',path:'/api/system/power',body:{action:'reboot'}})`);
  assert.equal(power.accepted, true); assert.equal(power.action, 'reboot');
  current = await evaluate(`nativeProbe('request',{method:'GET',path:'/api/status'})`);
  assert.equal(current.simulated, true); assert.equal(current.voice.enabled, false);
  assert.equal(current.control.power_pending, 'reboot'); assert.deepEqual(current.control.velocity, [0,0,0]);
  const powerBlocked = await evaluate(`nativeProbe('request',{method:'POST',path:'/api/control',body:{kind:'manual',vx:.1}}).then(()=>false,()=>true)`);
  assert.equal(powerBlocked, true, 'Confirmed power operation must block subsequent motion');
  assert.equal(exceptions.length,0,JSON.stringify(exceptions));
  socket.close();
  console.log('PASS: installed APK native HTTP, blank optional PIN login, state, mouth controls, voice/manual coexistence, release, audio pause, RTC envelope, four layouts, background behavior, stale-login rejection, simulated reboot and post-power motion rejection.');
})().catch(error => { console.error(error); process.exit(1); });
