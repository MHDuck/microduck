'use strict';
// Disposable browser + fake BLE/native/RTC only. No duck address is contacted.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { pathToFileURL } = require('node:url');
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const browser = process.env.DUCK_TEST_BROWSER || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'duck-wifi-ui-'));
const screenshots = fs.mkdtempSync(path.join(os.tmpdir(), 'duck-wifi-screens-'));
const child = spawn(browser, ['--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking', '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank'], { windowsHide: true, stdio: 'ignore' });
let socket, messageId = 0, scriptId, caseId = 0;
const pending = new Map();
function cdp(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++messageId;
    const timer = setTimeout(() => { pending.delete(id); reject(new Error('CDP timeout: ' + method)); }, 10000);
    pending.set(id, { resolve, reject, timer }); socket.send(JSON.stringify({ id, method, params }));
  });
}
async function evaluate(expression) {
  const result = await cdp('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
  if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception && result.exceptionDetails.exception.description || result.exceptionDetails.text);
  return result.result.value;
}
async function until(expression, timeout = 2500) {
  const end = Date.now() + timeout;
  while (Date.now() < end) { if (await evaluate(expression)) return; await sleep(20); }
  throw new Error('UI condition not reached: ' + expression);
}
async function screenshot(name) {
  const value = await cdp('Page.captureScreenshot', { format: 'png' });
  fs.writeFileSync(path.join(screenshots, name + '.png'), Buffer.from(value.data, 'base64'));
}
const mock = String.raw`
window.__errors=[];addEventListener('error',e=>__errors.push(e.message));addEventListener('unhandledrejection',e=>__errors.push(String(e.reason)));
window.__calls=[];window.__rpcCalls=[];window.__generation=0;
window.__models={walk:'walk.onnx',stand:'stand.onnx',sitstand:'sit.onnx'};
window.__state=()=>({t:performance.now()/1000,policy:'held',safety:{limp:false},move:{requested:[0,0,0],applied:[0,0,0]}});
window.WebSocket=class{
constructor(url){this.url=url;this.readyState=0;setTimeout(()=>{if(this.readyState===3)return;this.readyState=1;if(__scenario.wsFailure){if(this.onerror)this.onerror();}else this.emit({type:'welcome'});},5);}
emit(v){if(this.onmessage&&this.readyState===1)this.onmessage({data:JSON.stringify(v)});}
send(text){const m=JSON.parse(text);if(m.type==='list')setTimeout(()=>this.emit({type:'list',producers:[{id:'fake-duck'}]}),1);if(m.type==='startSession'){setTimeout(()=>this.emit({type:'sessionStarted',sessionId:'wifi-test'}),1);setTimeout(()=>this.emit({type:'peer',sessionId:'wifi-test',sdp:{type:'offer',sdp:'fake'}}),3);}}
close(){this.readyState=3;}
};
window.RTCPeerConnection=class{
async setRemoteDescription(){} async createAnswer(){return{type:'answer',sdp:'fake'}} async addIceCandidate(){}
async setLocalDescription(){setTimeout(()=>{if(this.closed)return;const dc=this.dc={label:'control',readyState:'connecting',send:text=>{for(const line of text.trim().split(/\r?\n/)){const r=JSON.parse(line);__rpcCalls.push(r);let result={accepted:true},error;
if(r.method==='system.info')result={name:'测试鸭',serial:__scenario.serial||'wifi-test'};
else if(r.method==='robot.subscribe'){result={accepted:true,...__models};setTimeout(()=>dc.onmessage&&dc.onmessage({data:JSON.stringify({method:'robot.state',params:__state()})}),1);}
else if(r.method==='robot.health'){if(__scenario.healthError)error={code:-32603,message:__scenario.healthError};else result={healthy:true,battery:{volts:7.5,percent:65},cpu_temp_c:45,motors:{max_c:38}};}
else if(r.method==='robot.mode')result={mode:'walk'};
else if(r.method==='net.status')result=__scenario.duck;
else if(r.method==='robot.speech')result={accepted:true,available:true,enabled:false,state:'off'};
else if(r.method==='robot.vision')result={accepted:true,available:false,enabled:false,state:'reserved'};
else if(r.method==='media.video')result={width:1280,height:720,rotate:0};
else error={code:-32601,message:'unexpected test RPC'};
setTimeout(()=>{if(dc.onmessage&&dc.readyState==='open')dc.onmessage({data:JSON.stringify({jsonrpc:'2.0',id:r.id,...(error?{error}:{result})})});},2);
}}};this.ondatachannel({channel:dc});dc.readyState='open';dc.onopen();this.connectionState='connected';this.onconnectionstatechange();this.timer=setInterval(()=>{if(dc.onmessage)dc.onmessage({data:JSON.stringify({method:'robot.state',params:__state()})});},150);},2);}
close(){this.closed=true;clearInterval(this.timer);if(this.dc)this.dc.readyState='closed';}
};
window.DuckNative={send:json=>{const r=JSON.parse(json);__calls.push(r);let result={ok:true},error;
if(r.op==='loadSettings')result={};
if(r.op==='appInfo')result={version:'0.1.2 UI TEST'};
if(r.op==='scan'){result={scanning:true};setTimeout(()=>duckNativeEvent({type:'scanDone',devices:[{address:'MOCK',name:'测试鸭',rssi:-35}]}),10);}
if(r.op==='connect')result={name:'测试鸭',serial:__scenario.serial||'wifi-test',host:__scenario.duck.ip4||'',network:{...__scenario.duck}};
if(r.op==='wifiInfo')result={...__scenario.phone};
if(r.op==='wifiProfiles')result={ssids:__scenario.saved||[]};
if(r.op==='forgetWifiProfile')result={ssids:__scenario.saved=__scenario.saved.filter(s=>s!==r.ssid)};
if(r.op==='request'&&r.path==='/api/diagnostics')result={robot:{available:true,diagnostics_supported:true,diagnostics:[{code:'imu.not_ready',severity:'error',device:'imu',message:'IMU 未就绪'}]},media:{diagnostics:[],camera:{present:true},microphone:{present:true},pipeline:{state:'running'}}};
if(r.op==='login'){
if(__scenario.loginError)error=__scenario.loginError;
else result={host:r.host,mode:'web',signallingPort:8443,networkGeneration:++__generation,network:{...__scenario.phone,target:r.host},...(__scenario.discoveryWarning?{discoveryWarning:__scenario.discoveryWarning}:{})};
}
if(r.op==='bleRpc'){
if(r.method==='net.status')result={...__scenario.duck};
else if(r.method==='net.scan')result={networks:__scenario.networks||[]};
else if(r.method==='net.connect'){
if(__scenario.joinFailure)result={outcome:'failed',reason:__scenario.joinFailure};
else{
  if(!__scenario.staleReport)__scenario.duck={state:'connected',ssid:r.params.ssid,ip4:__scenario.newIp||'192.168.5.77'};
  __scenario.saved=[r.params.ssid,...(__scenario.saved||[]).filter(s=>s!==r.params.ssid)].slice(0,5);
  result={outcome:'connected',ssids:__scenario.saved,profileWarning:__scenario.profileWarning};
}
}else error='Unexpected BLE method';
}
setTimeout(()=>duckNativeResult({id:r.id,...(error?{error}:{result})}),r.op==='wifiInfo'?(__scenario.phoneDelay||5):5);
}};
`;
async function load(scenario) {
  if (scriptId) await cdp('Page.removeScriptToEvaluateOnNewDocument', { identifier: scriptId });
  const source = 'window.__scenario=' + JSON.stringify(scenario) + ';' + mock;
  scriptId = (await cdp('Page.addScriptToEvaluateOnNewDocument', { source })).identifier;
  await cdp('Page.navigate', { url: pathToFileURL(path.resolve(__dirname, '../index.html')).href + '?case=' + (++caseId) });
  await until(`!!document.querySelector('.device-button')`);
  await evaluate(`document.querySelector('.device-button').click()`);
}
const duck = (ssid = 'Duck Office', ip4 = '192.168.3.130', state = 'connected') => ({ state, ssid, ip4 });
const phone = (ssid = 'Phone Home') => ({ ssid, ip4: '192.168.5.10', connected: true, transport: 'wifi' });

(async () => {
  try {
    const portFile = path.join(profile, 'DevToolsActivePort');
    for (let i = 0; i < 100 && !fs.existsSync(portFile); i++) await sleep(100);
    const port = fs.readFileSync(portFile, 'utf8').split(/\r?\n/)[0];
    const pages = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
    socket = new WebSocket(pages.find(page => page.type === 'page').webSocketDebuggerUrl);
    await new Promise((resolve, reject) => { socket.onopen = resolve; socket.onerror = reject; });
    socket.onmessage = event => {
      const message = JSON.parse(event.data), waiter = pending.get(message.id);
      if (!waiter) return;
      pending.delete(message.id); clearTimeout(waiter.timer);
      message.error ? waiter.reject(message.error) : waiter.resolve(message.result);
    };
    await cdp('Page.enable'); await cdp('Runtime.enable');
    await cdp('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 1, mobile: true });

    await load({ duck: { ...duck(), rssi_dbm: -64, signal: 68 }, phone: { ...phone(), rssi_dbm: -42, signal: 99 } });
    await until(`document.getElementById('wifiDialog').open`);
    assert.equal(await evaluate(`__calls.filter(r=>r.op==='login').length`), 0, 'Different known SSIDs must open provisioning before HTTP');
    assert.equal(await evaluate(`document.getElementById('duckWifiName').textContent`), 'Duck Office');
    assert.equal(await evaluate('dialogDuckWifiSignal.textContent'), '-64 dBm · 68%');
    assert.match(await evaluate(`document.getElementById('dialogDuckNetwork').textContent`), /已连接.*192.168.3.130/);
    assert.equal(await evaluate(`document.getElementById('dialogPhoneSsid').textContent`), 'Phone Home');
    assert.equal(await evaluate(`document.getElementById('wifiSsid').value`), 'Phone Home');
    assert.equal(await evaluate(`__calls.find(r=>r.op==='wifiInfo').requestPermission`), undefined, 'Automatic BLE comparison must not prompt for phone permissions');
    assert.equal(await evaluate(`document.querySelectorAll('.bottom-nav button').length`), 4);
    await screenshot('01-different-ssid');
    await evaluate('__scenario.duck.signal=56;delete __scenario.duck.rssi_dbm;refreshDuckWifi.click()');
    await until("dialogDuckWifiSignal.textContent==='56%' && duckWifiSignal.textContent==='56%'");
    await evaluate("duckNativeEvent({type:'disconnected'})");
    assert.equal(await evaluate('dialogDuckWifiSignal.textContent'), '—');
    await evaluate(`document.getElementById('wifiPassword').value='mock-only-password';document.getElementById('skipWifi').click()`);
    assert.equal(await evaluate(`document.getElementById('wifiPassword').value`), '');

    await load({ duck: duck('Known Duck'), phone: { ssid: '', connected: true, transport: 'wifi', ip4: '192.168.3.2', reason: '手机未授予读取SSID权限' }, loginError: '连接 192.168.3.130:8080 超时；路由 Wi-Fi' });
    await until(`document.getElementById('wifiDialog').open`);
    assert.equal(await evaluate(`document.getElementById('duckWifiName').textContent`), 'Known Duck', 'Phone SSID permissions must not hide duck SSID');
    assert.equal(await evaluate(`document.getElementById('phoneWifiName').textContent`), '名称未知');
    assert.equal(await evaluate(`document.getElementById('wifiSsid').value`), 'Known Duck');
    assert.match(await evaluate(`document.getElementById('networkErrorTitle').textContent`), /网页服务未响应.*8080/);
    await evaluate(`document.getElementById('skipWifi').click();document.querySelector('[data-tab=settings]').click();document.getElementById('readPhoneWifi').click()`);
    await sleep(50);
    assert.equal(await evaluate(`__calls.filter(r=>r.op==='wifiInfo').at(-1).requestPermission`), true, 'Only explicit reading may request permission');

    await load({ duck: duck('Same Wi-Fi'), phone: phone('Same Wi-Fi'), loginError: '连接 192.168.3.130:8080 超时；路由 Wi-Fi' });
    await until(`document.getElementById('wifiDialog').open`);
    assert.match(await evaluate(`document.getElementById('networkComparison').textContent`), /名称相同.*不代表/);
    await evaluate(`document.getElementById('skipWifi').click();document.getElementById('toast').className=''`);
    assert.equal(await evaluate(`document.getElementById('networkError').hidden`), false, 'Failure diagnostics must persist beyond a toast');
    assert.match(await evaluate(`document.getElementById('networkErrorMessage').textContent`), /192.168.3.130/);
    await evaluate(`document.getElementById('fixNetworkWifi').click()`);
    assert.equal(await evaluate(`document.getElementById('wifiDialog').open`), true);
    await screenshot('02-same-name-web-timeout');
    await evaluate(`document.getElementById('skipWifi').click();delete __scenario.loginError;document.getElementById('retryNetwork').click()`);
    await until(`document.getElementById('connectionLabel').textContent==='已连接'`);
    assert.equal(await evaluate(`document.getElementById('networkError').hidden`), true, 'A successful explicit retry clears the persistent error');
    assert.equal(await evaluate(`document.getElementById('duckWifiName').textContent`), 'Same Wi-Fi');
    await evaluate('Object.assign(__scenario.duck,{rssi_dbm:-52,signal:84})');
    await until("duckWifiSignal.textContent==='-52 dBm · 84%' && systemWifiSignal.textContent==='-52 dBm · 84%'", 3500);
    await screenshot('07-duck-wifi-signal');
    await evaluate('delete __scenario.duck.rssi_dbm;refreshSystem.click()');
    await until("duckWifiSignal.textContent==='84%'");
    await evaluate('delete __scenario.duck.signal;refreshSystem.click()');
    await until("duckWifiSignal.textContent==='—' && systemWifiSignal.textContent==='—'");
    await evaluate('__scenario.duck.rssi_dbm=-78;refreshSystem.click()');
    await until("duckWifiSignal.textContent==='-78 dBm'");
    await evaluate("duckNativeEvent({type:'networkLost',reason:'test'})");
    assert.equal(await evaluate('duckWifiSignal.textContent'), '—', 'Do not reuse the LAN sample after a disconnect with BLE still connected');

    await load({ duck: duck('Same Wi-Fi'), phone: phone('Same Wi-Fi'), wsFailure: true, discoveryWarning: '192.168.3.130:8080 网页入口超时；尝试8443信令' });
    await until(`document.getElementById('wifiDialog').open`);
    assert.match(await evaluate(`document.getElementById('networkErrorTitle').textContent`), /控制通道未就绪/);
    assert.match(await evaluate(`document.getElementById('networkErrorMessage').textContent`), /8080 网页入口超时/);
    assert.match(await evaluate(`document.getElementById('networkErrorMessage').textContent`), /8443/);
    assert.equal(await evaluate(`__calls.filter(r=>r.op==='releaseNetwork').length`), 0, 'Read-only diagnostics retain the selected network when RTC fails');
    assert.equal(await evaluate(`document.getElementById('controlHardwareBadge').textContent`), '1 项异常');
    assert.match(await evaluate(`document.getElementById('controlHardwareList').textContent`), /IMU 未就绪/);
    const diagnosticReads = await evaluate(`__calls.filter(r=>r.path==='/api/diagnostics').length`);
    await sleep(2200);
    assert.ok(await evaluate(`__calls.filter(r=>r.path==='/api/diagnostics').length`) > diagnosticReads, 'Diagnostics keep polling with RTC offline');
    await evaluate(`document.getElementById('skipWifi').click();document.getElementById('disconnectDevice').click()`);
    await until(`document.getElementById('controlHardwareBadge').textContent==='数据已过期'`);

    await load({ duck: duck('Same Wi-Fi'), phone: phone('Same Wi-Fi'), healthError: 'robotd 状态服务未响应' });
    await until(`document.getElementById('wifiDialog').open`);
    assert.match(await evaluate(`document.getElementById('networkErrorTitle').textContent`), /鸭子状态读取失败/);
    assert.match(await evaluate(`document.getElementById('networkErrorMessage').textContent`), /robotd 状态服务未响应/);
    assert.equal(await evaluate(`document.getElementById('duckWifiName').textContent`), 'Same Wi-Fi');

    await load({ duck: duck('Joining Duck', null, 'connecting'), phone: phone('Phone Home'), phoneDelay: 180 });
    await until(`document.getElementById('wifiDialog').open`, 150);
    assert.equal(await evaluate(`__calls.some(r=>r.op==='login')`), false);
    assert.match(await evaluate(`document.getElementById('dialogDuckNetwork').textContent`), /正在连接.*未取得 IP/);
    await sleep(200);
    assert.equal(await evaluate(`document.getElementById('wifiSsid').value`), 'Phone Home', 'Late phone details may update an untouched default');

    await load({ duck: duck(), phone: phone(), joinFailure: 'bad_key' });
    await until(`document.getElementById('wifiDialog').open`);
    await evaluate(`document.getElementById('wifiPassword').value='12345678';document.getElementById('wifiForm').requestSubmit()`);
    assert.equal(await evaluate(`document.getElementById('wifiPassword').value`), '', 'Clear the password before asynchronous BLE work');
    await until(`document.getElementById('wifiResult').classList.contains('error')&&!document.getElementById('saveWifi').disabled`);
    assert.equal(await evaluate(`document.getElementById('wifiDialog').open`), true);
    assert.equal(await evaluate(`document.getElementById('wifiPassword').value`), '');
    assert.match(await evaluate(`document.getElementById('wifiResult').textContent`), /密码不正确/);
    assert.equal(await evaluate(`__calls.filter(r=>r.op==='login').length`), 0);
    assert.deepEqual(await evaluate(`__calls.filter(r=>r.op==='bleRpc').map(r=>r.method)`), ['net.connect', 'net.status']);
    await screenshot('03-retry-password');
    await evaluate(`delete __scenario.joinFailure;document.getElementById('wifiPassword').value='12345678';document.getElementById('wifiForm').requestSubmit()`);
    await until(`document.getElementById('connectionLabel').textContent==='已连接'&&!document.getElementById('wifiDialog').open`);
    assert.equal(await evaluate(`document.getElementById('duckWifiName').textContent`), 'Phone Home');
    assert.match(await evaluate(`document.getElementById('duckWifiAddress').textContent`), /192.168.5.77/);
    assert.equal(await evaluate(`document.getElementById('miniTemp').textContent`), '45°C');
    assert.equal(await evaluate(`__calls.some(r=>r.op==='saveSettings'&&JSON.stringify(r.value).includes('12345678'))`), false);
    assert.equal(await evaluate(`__rpcCalls.some(r=>['robot.move','robot.enable','robot.stop','robot.mouth','robot.head','robot.do'].includes(r.method))`), false, 'BLE provisioning and control initialization must not move a duck');
    await evaluate(`__scenario.phone={ssid:'',connected:true,transport:'cellular',ip4:'10.0.0.2'};duckNativeEvent({type:'networkLost',reason:'手机 Wi-Fi 路由已断开'});`);
    await sleep(50);
    assert.equal(await evaluate(`document.getElementById('connectionLabel').textContent`), '自动重连 0/10');
    assert.equal(await evaluate(`document.getElementById('systemBle').textContent`), '已连接');
    assert.equal(await evaluate(`document.getElementById('duckWifiName').textContent`), 'Phone Home');
    assert.match(await evaluate(`document.getElementById('duckNetworkUpdated').textContent`), /最近/);
    assert.match(await evaluate(`document.getElementById('networkErrorMessage').textContent`), /手机 Wi-Fi 路由已断开/);
    assert.equal(await evaluate(`document.getElementById('zeroMotion').disabled`), true);

    await cdp('Emulation.setDeviceMetricsOverride', { width: 320, height: 480, deviceScaleFactor: 1, mobile: true });
    await evaluate(`document.getElementById('fixNetworkWifi').click();document.getElementById('wifiPassword').focus();document.getElementById('wifiPassword').scrollIntoView({block:'center'});`);
    await sleep(60);
    const layout = await evaluate(`(()=>{const d=document.getElementById('wifiDialog').getBoundingClientRect(),p=document.getElementById('wifiPassword').getBoundingClientRect();return{viewport:innerWidth,scroll:document.documentElement.scrollWidth,top:d.top,bottom:d.bottom,height:innerHeight,passwordTop:p.top,passwordBottom:p.bottom}})()`);
    assert.ok(layout.scroll <= layout.viewport, JSON.stringify(layout));
    assert.ok(layout.top >= 0 && layout.bottom <= layout.height + 1, JSON.stringify(layout));
    assert.ok(layout.passwordTop >= 0 && layout.passwordBottom <= layout.height, 'Password must remain reachable with a reduced keyboard viewport');
    await screenshot('04-small-keyboard-viewport');
    const beforeEnter = await evaluate(`__calls.filter(r=>r.op==='bleRpc'&&r.method==='net.connect').length`);
    await evaluate(`__scenario.joinFailure='bad_key';document.getElementById('wifiPassword').value='12345678';document.getElementById('wifiPassword').focus()`);
    await cdp('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: '\r', unmodifiedText: '\r' });
    await cdp('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
    await until(`__calls.filter(r=>r.op==='bleRpc'&&r.method==='net.connect').length===${beforeEnter + 1}`);
    await until(`document.getElementById('wifiResult').classList.contains('error')&&!document.getElementById('saveWifi').disabled`);
    assert.equal(await evaluate(`document.getElementById('wifiPassword').value`), '', 'Keyboard submit uses the same clearing and retry flow');
    assert.deepEqual(await evaluate(`__errors`), []);
    await cdp('Emulation.setDeviceMetricsOverride', { width: 360, height: 760, deviceScaleFactor: 1, mobile: true });
    const saved = ['手机热点', '办公室', '测试网络 2.4G', 'Guest<test>', 'abcdefghijklmnopqrstuvwxyz123456'];
    await load({ duck: duck('办公室'), phone: phone('其他网络'), saved });
    await until(`document.querySelectorAll('.wifi-switch').length===5`);
    assert.equal(await evaluate(`document.querySelectorAll('.wifi-switch')[1].disabled`), true);
    assert.equal(await evaluate(`wifiDialog.scrollWidth<=wifiDialog.clientWidth`), true);
    await screenshot('05-saved-networks');
    await evaluate(`__calls.length=0;wifiPassword.value='unrelated';const row=document.querySelector('.wifi-switch');row.click();row.click()`);
    await until(`!saveWifi.disabled && wifiResult.textContent.includes('192.168.5.77')`);
    assert.deepEqual(await evaluate(`__calls.map(r=>r.method||r.op)`), ['net.connect','net.status','wifiInfo']);
    assert.deepEqual(await evaluate(`__calls[0].params`), {ssid:'手机热点'});
    assert.equal(await evaluate(`__calls[0].useSaved && !wifiPassword.value && !wifiResult.classList.contains('error')`), true);
    assert.equal(await evaluate(`dialogPhoneSsid.textContent`), '其他网络');
    assert.equal(await evaluate(`hostInput.value`), '192.168.5.77');
    await screenshot('06-switched-hotspot');
    await evaluate(`__scenario.joinFailure='bad_key';document.querySelectorAll('.wifi-switch')[1].click()`);
    await until(`!saveWifi.disabled && wifiResult.classList.contains('error')`);
    assert.equal(await evaluate(`document.querySelectorAll('.wifi-switch').length`), 5);
    assert.equal(await evaluate(`wifiSsid.value`), '办公室');
    await evaluate(`delete __scenario.joinFailure;__scenario.staleReport=true;document.querySelectorAll('.wifi-switch')[1].click()`);
    await until(`!saveWifi.disabled && wifiResult.textContent.includes('尚未确认')`);
    await evaluate(`delete __scenario.staleReport;__scenario.newIp='192.168.3.130';document.querySelector('.wifi-switch').click()`);
    await until(`!saveWifi.disabled && wifiResult.textContent.includes('192.168.3.130')`);
    assert.equal(await evaluate(`__calls.some(r=>['login','openWifiSettings'].includes(r.op))`), false);
    await evaluate(`window.confirm=()=>true;document.querySelector('.wifi-forget').click()`);
    await until(`document.querySelectorAll('.wifi-switch').length===4`);
    assert.equal(await evaluate(`__calls.at(-1).op`), 'forgetWifiProfile');
    assert.equal(await evaluate(`dialogDuckSsid.textContent`), '办公室');
    assert.deepEqual(await evaluate(`__errors`), []);
    console.log('PASS: five recent networks, known SSID mismatch, no duplicate submission, stale status, local forget.');
    const serial = 'C49E7EFB2CA4';
    await load({ serial, duck: duck('Office'), phone: phone('Phone Home'), saved: ['Phone Home'], profileWarning: true });
    await until("!!document.querySelector('.wifi-switch')");
    await evaluate("document.querySelector('.wifi-switch').click()");
    await until("connectionLabel.textContent==='已连接' && !wifiDialog.open");
    assert.equal(await evaluate("__calls.filter(r=>r.op==='login').at(-1).host"), '192.168.5.77');
    await evaluate("__calls=[];__scenario.duck={state:'connecting'};duckNativeEvent({type:'networkLost',reason:'test'})");
    await until("dialogDuckNetwork.textContent.includes('未取得 IP')", 4000);
    assert.equal(await evaluate("__calls.some(r=>r.op==='login')"), false, 'Never reuse a stale IP while DHCP is pending');
    await evaluate("__scenario.duck={state:'connected',ip4:'192.168.5.91',ssid:'Phone Home'}");
    await until("connectionLabel.textContent==='已连接'", 8000);
    assert.deepEqual(await evaluate("__calls.filter(r=>r.op==='login').map(r=>r.host)"), ['192.168.5.91']);
    assert.equal(await evaluate("systemBle.textContent"), '已连接');
    await load({ serial, duck: {state:'connecting'}, phone: phone('Home'), networks: [{ssid:'Other'}, {ssid:'Home',saved:true}] });
    await until('wifiDialog.open && !dialogReconnectWifi.disabled');
    await evaluate("dialogReconnectWifi.click();dialogReconnectWifi.click()");
    await until("connectionLabel.textContent==='已连接' && !wifiDialog.open");
    assert.deepEqual(await evaluate("__calls.filter(r=>r.method==='net.connect').map(r=>[r.useDeviceProfile,r.params])"), [[true,{ssid:'Home'}]]);
    await load({ serial, duck: {state:'connecting'}, phone: phone('Home') });
    await until('wifiDialog.open');
    await evaluate("dialogReconnectWifi.click()");
    await until("wifiResult.textContent.includes('未找到') && !saveWifi.disabled");
    assert.equal(await evaluate("__calls.some(r=>r.method==='net.connect'||r.op==='login')"), false);
    await evaluate("__scenario.duck={state:'connected',ssid:'Home',ip4:'192.168.5.50'};skipWifi.click();reconnectWifi.click()");
    await until("connectionLabel.textContent==='已连接'");
    assert.equal(await evaluate("__calls.filter(r=>r.op==='login').at(-1).host"), '192.168.5.50');
    assert.equal(await evaluate("__calls.some(r=>r.method==='net.connect')"), false);
    assert.deepEqual(await evaluate("__errors"), []);
    await load({serial, duck:duck('Office'), phone:{transport:'cellular',connected:true,target:'192.168.3.130'}});
    await until("wifiDialog.open && wifiDialogReason.textContent.includes('路由')");
    await until("connectionLabel.textContent==='等待 Wi-Fi'", 3500);
    assert.equal(await evaluate("__calls.some(r=>r.op==='login')"), false);
    await evaluate("__scenario.phone={transport:'hotspot',connected:true,target:'192.168.3.130'}");
    await until("connectionLabel.textContent==='已连接' && !wifiDialog.open", 8000);
    assert.deepEqual(await evaluate("__errors"), []);
    console.log('PASS: saved profile recovery, DHCP address change, BLE-only retry, missing AP, phone route recovery and both reconnect buttons.');
    console.log('PASS: immediate BLE SSID/state/IP; mismatch before HTTP; unknown phone SSID; persistent web/WS diagnostics; no-IP prompt; password failure/retry/success; native binding cleanup; lost LAN preserves BLE; board temperature; 320px keyboard viewport.');
    console.log('Screenshots: ' + screenshots);
  } finally {
    if (socket) { try { await cdp('Browser.close'); } catch {} socket.close(); }
    child.kill();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
