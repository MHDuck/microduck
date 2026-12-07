'use strict';
// Only an emulator may run this test. A live duck is queried without any control RPC.
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const adb = process.env.ADB || 'D:/Android/SDK/platform-tools/adb.exe';
const device = process.env.ANDROID_SERIAL || 'emulator-5554';
const host = process.env.DUCK_READONLY_HOST || '';
assert(device.startsWith('emulator-'), 'Read-only test must target an Android emulator');
assert(/^(?:[0-9]{1,3}\.){3}[0-9]{1,3}$/.test(host) && host.split('.').every(part => Number(part) <= 255), 'Set DUCK_READONLY_HOST to the explicitly authorized duck IPv4 address');
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
function shell(...args) { return execFileSync(adb, ['-s', device, ...args], { encoding: 'utf8' }).trim(); }
let socket;
let nextId = 1;
const waiting = new Map();
const exceptions = [];
function call(method, params = {}) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { waiting.delete(id); reject(new Error(`CDP timeout: ${method}`)); }, 20000);
    waiting.set(id, { resolve, reject, timer });
    socket.send(JSON.stringify({ id, method, params }));
  });
}
async function evaluate(expression) {
  const result = await call('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
  assert(!result.exceptionDetails, JSON.stringify(result.exceptionDetails));
  return result.result.value;
}
const guard = `(() => {
  const expectedHost = ${JSON.stringify(host)};
  window.__readonlyViolations=[];window.__readonlyNativeCalls=[];window.__readonlyRpcCalls=[];window.__readonlyWireCalls=[];window.__readonlyResults={};window.__readonlyLogin=null;
  function allowed(method,params){
    if(!params||typeof params!=='object'||Array.isArray(params))return false;
    if(method==='robot.subscribe')return Object.keys(params).length===1&&params.hz===2;
    if(method==='robot.joints'||method==='robot.audio')return Object.keys(params).length===1&&params.op==='status';
    return ['media.video','system.info','net.status','robot.health','robot.mode','robot.speech','robot.vision'].includes(method)&&Object.keys(params).length===0;
  }
  function reject(kind,value){window.__readonlyViolations.push({kind,value});return new Error('只读验证已阻止控制或设置调用');}
  let core;
  Object.defineProperty(window,'DuckCore',{configurable:true,get:()=>core,set:value=>{
    core=value;const prototype=value.DuckRTC.prototype;const originalRpc=prototype.rpc;
    prototype.rpc=function(method,params={},...rest){
      window.__readonlyRpcCalls.push({method,params});
      if(!allowed(method,params))return Promise.reject(reject('rpc',{method,params}));
      return originalRpc.call(this,method,params,...rest).then(result=>{window.__readonlyResults[method]=result;return result;});
    };
    const originalCreate=prototype.createPeer;
    prototype.createPeer=function(...args){
      originalCreate.apply(this,args);const pc=this.pc;const originalChannel=pc.ondatachannel;
      pc.ondatachannel=function(event){const dc=event.channel;const send=dc.send.bind(dc);
        dc.send=function(data){
          if(typeof data!=='string')throw reject('wire','non-text packet');
          for(const line of data.trim().split(/\\r?\\n/)){
            let message;try{message=JSON.parse(line);}catch{throw reject('wire','invalid JSON');}
            if(!allowed(message.method,message.params||{}))throw reject('wire',{method:message.method,params:message.params});
            window.__readonlyWireCalls.push({method:message.method,params:message.params||{}});
          }
          return send(data);
        };return originalChannel.call(this,event);
      };
    };
  }});
  // Android injects its Java interface after the new-document hook. Install its guard
  // once the real interface and app callback both exist, before clicking Connect.
  function installNativeGuard(){
    if(window.__readonlyNativeGuard)return;
    const original=window.DuckNative,callback=window.duckNativeResult;
    if(!original||typeof original.send!=='function'||typeof callback!=='function')return;
    const ids=new Map();
    const wrapper={send:text=>{
      const request=JSON.parse(text);window.__readonlyNativeCalls.push({op:request.op,mode:request.mode,host:request.host});
      const allowedOp=['scan','wifiInfo','appInfo','loadSettings','saveSettings','setIdentity'].includes(request.op)
        ||request.op==='login'&&(request.mode===undefined||request.mode==='web')&&request.host===expectedHost&&!Object.hasOwn(request,'pin');
      if(!allowedOp){const error=reject('native',{op:request.op,mode:request.mode});queueMicrotask(()=>window.duckNativeResult({id:request.id,error:error.message}));return;}
      ids.set(request.id,request);original.send(text);
    }};
    window.DuckNative=wrapper;
    if(window.DuckNative!==wrapper)throw new Error('Read-only native guard could not be installed');
    window.duckNativeResult=message=>{const value=typeof message==='string'?JSON.parse(message):message;const request=ids.get(value.id);ids.delete(value.id);
      if(request&&request.op==='login'&&!value.error)window.__readonlyLogin=value.result;
      return callback(message);
    };
    window.__readonlyNativeGuard=true;
  }
  window.__installReadonlyNativeGuard=installNativeGuard;
  addEventListener('DOMContentLoaded',installNativeGuard);
  installNativeGuard();
})();`;

(async () => {
  let installation;
  try {
    const pid = shell('shell', 'pidof', 'cn.microduck.controller');
    assert(pid, 'Start the installed app before running this test');
    shell('forward', 'tcp:9223', `localabstract:webview_devtools_remote_${pid}`);
    const pages = await (await fetch('http://127.0.0.1:9223/json')).json();
    assert(pages[0], 'No app WebView');
    socket = new WebSocket(pages[0].webSocketDebuggerUrl);
    await new Promise((resolve, reject) => { socket.onopen = resolve; socket.onerror = reject; });
    socket.onmessage = event => {
      const message = JSON.parse(event.data);
      if (message.method === 'Runtime.exceptionThrown') exceptions.push(message.params.exceptionDetails);
      const entry = waiting.get(message.id);
      if (!entry) return;
      waiting.delete(message.id); clearTimeout(entry.timer);
      message.error ? entry.reject(new Error(JSON.stringify(message.error))) : entry.resolve(message.result);
    };
    await call('Page.enable'); await call('Runtime.enable');
    installation = await call('Page.addScriptToEvaluateOnNewDocument', { source: guard });
    exceptions.length = 0; // Runtime.enable may replay errors from the page before this test.
    await call('Page.reload', { ignoreCache: true });
    let ready = false;
    for (let i = 0; i < 80; i++) {
      try { ready = await evaluate(`window.__installReadonlyNativeGuard&&window.__installReadonlyNativeGuard();!!(window.__readonlyNativeGuard&&window.DuckCore&&document.getElementById('connectionMode')&&window.duckNativeResult)`); } catch {}
      if (ready) break;
      await sleep(250);
    }
    assert(ready, 'Read-only guard and app must be ready');
    await evaluate(`document.getElementById('closeDevices').click();document.querySelector('.bottom-nav [data-tab="settings"]').click();document.getElementById('connectionMode').value='web';document.getElementById('connectionMode').onchange();document.getElementById('lanPin').value='';document.getElementById('hostInput').value=${JSON.stringify(host)};document.getElementById('lanConnect').click();`);
    let connected = false;
    for (let i = 0; i < 160; i++) {
      connected = await evaluate(`document.getElementById('connectionLabel').textContent==='已连接'`);
      if (connected) break;
      const violations = await evaluate(`window.__readonlyViolations`);
      assert.deepEqual(violations, [], 'A control or service call was blocked during a read-only connection');
      await sleep(250);
    }
    assert(connected, await evaluate(`document.getElementById('toast').textContent`));
    const login = await evaluate(`window.__readonlyLogin`);
    assert.equal(login.mode, 'web'); assert.equal(login.host, host);
    assert(Number.isInteger(login.signallingPort) && login.signallingPort >= 1 && login.signallingPort <= 65535);
    const summary = await evaluate(`({name:document.getElementById('duckName').textContent,battery:document.getElementById('miniBattery').textContent,temperature:document.getElementById('miniTemp').textContent,health:window.__readonlyResults['robot.health'],native:window.__readonlyNativeCalls,wire:window.__readonlyWireCalls,violations:window.__readonlyViolations})`);
    assert.deepEqual(summary.violations, []);
    assert(summary.health && typeof summary.health.healthy === 'boolean', 'Health must come from a real read-only RPC response');
    assert(summary.wire.some(call => call.method === 'robot.health'));
    assert(!summary.native.some(call => ['request','controlEnvelope','pickUpload','bleRpc','connect'].includes(call.op)), 'Web mode must not call native 8081 or hardware operations');
    assert.equal(exceptions.length, 0, JSON.stringify(exceptions));
    const output = path.resolve(__dirname, '../dist/screenshots'); fs.mkdirSync(output, { recursive: true });
    shell('shell', 'screencap', '-p', '/sdcard/duck-readonly.png');
    shell('pull', '/sdcard/duck-readonly.png', path.join(output, 'web-readonly.png'));
    console.log('PASS: emulator default 8080 discovery + RTC read-only system/health; no service API, controls, settings, or motion sent.');
    console.log(JSON.stringify({ host, signallingPort: login.signallingPort, name: summary.name, battery: summary.battery, temperature: summary.temperature, rpcMethods: [...new Set(summary.wire.map(call => call.method))] }));
    console.log('Read-only guards stay active in this page until it is reloaded.');
  } finally {
    if (socket) {
      if (installation) await call('Page.removeScriptToEvaluateOnNewDocument', { identifier: installation.identifier }).catch(() => {});
      socket.close();
    }
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
