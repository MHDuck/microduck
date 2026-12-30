'use strict';
// Uses a disposable Edge profile and a fake native bridge. It never connects to a duck.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { pathToFileURL } = require('node:url');
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const edge = process.env.DUCK_TEST_BROWSER || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
if (!fs.existsSync(edge)) throw new Error('Set DUCK_TEST_BROWSER to an Edge/Chromium executable.');
const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'duck-ui-test-'));
const output = fs.mkdtempSync(path.join(os.tmpdir(), 'duck-ui-screens-'));
const child = spawn(edge, ['--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking', '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank'], { windowsHide: true, stdio: 'ignore' });
let socket;
let nextId = 1;
const waiting = new Map();
function cdp(method, params = {}) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { waiting.delete(id); reject(new Error(`CDP timeout: ${method}`)); }, 10000);
    waiting.set(id, { resolve, reject, timer });
    socket.send(JSON.stringify({ id, method, params }));
  });
}
async function evaluate(expression) {
  const result = await cdp('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
  if (result.exceptionDetails) throw new Error(result.exceptionDetails.text + ': ' + (result.exceptionDetails.exception && result.exceptionDetails.exception.description));
  return result.result.value;
}
async function screenshot(name) {
  const result = await cdp('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
  fs.writeFileSync(path.join(output, `${name}.png`), Buffer.from(result.data, 'base64'));
}
const mock = `
window.__errors=[];addEventListener('error',e=>window.__errors.push(e.message));addEventListener('unhandledrejection',e=>window.__errors.push(String(e.reason)));
window.__hardwareRevision=2;window.__v2Incompatible=false;
window.__updateStatus=()=>[{component:'daemon',installed:window.__updated?'0.10.0':'0.9.0',phase:'idle',hardware_revision:window.__hardwareRevision}];
window.__updateCheck=()=>window.__v2Incompatible?{state:'incompatible',candidate:'0.10.0',reason:'未检测到 /dev/ttyS5，V1 硬件不可安装 V2 更新'}:window.__updated?{state:'up_to_date',installed:'0.10.0'}:{state:'available',installed:'0.9.0',candidate:'0.10.0',changelog:'修复蓝牙连接；新增升级入口 <img src=x onerror=alert(1)>',mandatory:false};
window.__calls=[]; window.__rpcCalls=[]; window.__signalCalls=[]; window.__stopLatched=false; window.__voice=true; window.__mode='web'; window.__driveMode='walk';
window.__loginTimes=[];window.__loginHold=false;window.__finishLogin=null;
window.__phoneRequests=[];window.__phonePending=null;window.__phoneLast=null;window.__phoneError='';window.__phoneHoldLoading=false;
window.__phoneReply=(text,request=window.__phoneLast,extra={})=>{if(window.__phonePending===request)window.__phonePending=null;window.duckNativeResult({id:request.id,result:{text,session:request.session,onDevice:true,...extra}});};
window.__deviceSerial='ui-test';window.__nativeSerial='default';window.__settingsBySerial={'ui-test':{actionsPerPage:4}};window.__loadingSettings=0;window.__settingsReadDelay=0;
window.__audioSupported=false;window.__audio={accepted:true,available:true,mouth_audio:true,stop_supported:true,playing:null,mouth:false,state:'idle'};
window.__audioLibrarySupported=false;window.__audioLibrary={uploads:true,builtin_overrides:true,items:[],overrides:{},tags:['alarm','greet','inquire','peck','chirp','coo','laugh','wheee']};
window.__uploadName='phone-selected.wav';window.__uploadError='';window.__uploadHold=false;window.__uploadReply=null;
window.__servoSupported=false;window.__servoActive=false;window.__servoFresh=true;window.__servoToken='';window.__servoSeq=0;window.__servoCount=0;window.__servoExpires=0;
window.__servoIds=[20,21,22,23,24,30,31,32,33,34,10,11,12,13,14];window.__servoPositions=window.__servoIds.map((id,index)=>id===34?.1:(index-7)*.04);window.__servoTargets={};window.__servoEnabled={};
window.__jointState=()=>({accepted:true,active:window.__servoActive,lease_ms:1500,fresh:window.__servoFresh,blocked_reason:window.__servoBlockedReason,joints:window.__servoIds.map((id,index)=>({id,index,name:'servo-'+id,min:id===34?0:id===20?-.5:-.7,max:id===34?.6:id===20?.5:.7,position:window.__servoPositions[index],target:window.__servoTargets[id]??window.__servoPositions[index],enabled:!!window.__servoEnabled[id]}))});
window.__health={healthy:true,imu:{ready:true},torque_off:false,battery:{percent:85,volts:7.6},motors:{max_c:38,hottest:'左腿'},cpu_temp_c:45};
window.__policy='stand';window.__rpcDelay={};window.__timedMotions=false;
window.__robotState=()=>({t:performance.now()/1000,policy:window.__policy,safety:{limp:false,gravity:[0,0,-1]},move:{requested:[0,0,0],applied:[0,0,0]},joints:[...window.__servoPositions]});
window.__emitPolicy=(policy,t,remaining)=>{window.__policy=policy;const state=window.__robotState();if(t!==undefined)state.t=t;if(remaining!==undefined)state.safety.fall={recovery_active:true,recovery_remaining_s:remaining};window.__cameraChannel.onmessage({data:JSON.stringify({jsonrpc:'2.0',method:'robot.state',params:state})+'\\n'});return state.t;};
window.__models={items:[],slots:{walk:{path:'/walk.onnx'},stand:{path:'/stand.onnx'},sitstand:{path:'/sit.onnx'},ground_pick:{path:'/pick.onnx'},kick_left:{path:'/left.onnx'},kick_right:{path:'/right.onnx'},roulade:{path:'/roll.onnx'}},training:'ui-test-61-14',rollback_available:false};
window.__status=()=>({ok:true,name:'橙子鸭',serial:window.__deviceSerial,simulated:true,mode:{mode:window.__driveMode},telemetry_stale:false,health:window.__health,state:window.__robotState(),network:{ssid:'Duck Home',ip4:'192.168.1.2'},voice:{enabled:window.__voice,running:window.__voice},control:{stop_latched:window.__stopLatched},models:window.__models});
window.WebSocket=class{
constructor(url){this.url=url;this.readyState=0;window.__lastSocket=this;if(window.__mode==='web'||window.__serviceHandshake)setTimeout(()=>{this.readyState=1;this.emit({type:'welcome',peerId:'test-client'});},5);}
emit(value){if(this.readyState===1&&this.onmessage)this.onmessage({data:JSON.stringify(value)});}
close(){this.readyState=3;}
send(text){const m=JSON.parse(text);window.__signalCalls.push(m);if(m.type==='list')setTimeout(()=>this.emit({type:'list',producers:[{id:'test-duck'}]}),2);if(m.type==='startSession'){setTimeout(()=>this.emit({type:'sessionStarted',sessionId:'test-session'}),2);setTimeout(()=>this.emit({type:'peer',sessionId:'test-session',sdp:{type:'offer',sdp:'fake-offer'}}),4);}}
};
window.RTCPeerConnection=class{
constructor(){this.connectionState='new';this.closed=false;window.__cameraPeer=this;}
async setRemoteDescription(value){this.remoteDescription=value;}
async createAnswer(){return{type:'answer',sdp:'fake-answer'};}
async addIceCandidate(){}
async setLocalDescription(){setTimeout(()=>{if(this.closed)return;const dc=this.dc={label:'control',readyState:'connecting',send:text=>{for(const line of text.trim().split(/\\r?\\n/)){const r=JSON.parse(line);window.__rpcCalls.push(r);let result={accepted:true};let error;
if(r.method==='media.video')result={width:1280,height:720,rotate:0};
else if(r.method==='voice.chat'){
  const {op,turn_id}=r.params;
  if(op==='enable')window.__chatOn=true;
  if(op==='disable')window.__chatOn=false;
  result=op==='submit'?{state:'thinking',turn_id}:{enabled:!!window.__chatOn,state:window.__chatOn?'ready':'disabled'};
}
else if(r.method==='system.info')result={name:'橙子鸭',serial:window.__deviceSerial,uptime_seconds:123,...(window.__se9?{variant:'se9',axes:9,platform:'esp32s3'}:{})};
else if(r.method==='update.status')result=window.__updateStatus();
else if(r.method==='update.check')result=window.__updateCheck();
else if(r.method==='robot.subscribe'){result=Object.fromEntries(Object.entries(window.__models.slots).map(([k,v])=>[k,v.path]));setTimeout(()=>dc.onmessage&&dc.onmessage({data:JSON.stringify({jsonrpc:'2.0',method:'robot.state',params:window.__robotState()})+'\\n'}),8);}
else if(r.method==='robot.health'){if(window.__healthError)error=window.__healthError;else result=window.__health;}
else if(r.method==='robot.enable'){
if(window.__unknownIgnore&&Object.hasOwn(r.params,'ignore_protection'))error={code:-32602,message:'unknown field ignore_protection'};
else if(window.__enableError)error=window.__enableError;
else if(window.__enableRefused)result={accepted:false,reason:'safety protection latched'};
}
else if(r.method==='robot.init'&&window.__initError)error=window.__initError;
else if(r.method==='robot.mode')result={mode:window.__driveMode};
else if(r.method==='robot.setMode'){if(window.__modeRefused)result={accepted:false,reason:'roller model missing'};else setTimeout(()=>{window.__driveMode=r.params.mode;},200);}
else if(r.method==='net.status')result=window.__netStatus||{state:'connected',ssid:'Duck Home',ip4:'192.168.1.2'};
else if(r.method==='robot.speech'&&window.__esp32)result={available:false,enabled:false,state:'unavailable'};
else if(r.method==='robot.speech'){if(typeof r.params.enabled==='boolean')window.__voice=r.params.enabled;result={accepted:true,available:true,enabled:window.__voice,state:window.__voice?'on':'off'};}
else if(r.method==='robot.vision')error={code:-32601,message:'vision is unavailable'};
else if(r.method==='app.control'){if(r.params.kind==='stop')window.__stopLatched=true;if(r.params.kind==='release')window.__stopLatched=false;result={ok:true,control:{stop_latched:window.__stopLatched}};}
else if(r.method==='robot.do'&&window.__timedMotions&&['handstand','hop_stable'].includes(r.params.skill))setTimeout(()=>window.__emitPolicy(r.params.skill==='handstand'?'handstand_setup':'hop_stable'),20);
else if(r.method==='robot.stop'&&window.__timedMotions)setTimeout(()=>window.__emitPolicy('stand'),15);
else if(r.method==='robot.stop'&&window.__autoPosture)setTimeout(()=>window.__emitPolicy(window.__policy),15);
else if(r.method==='robot.do'&&window.__autoPosture&&r.params.skill==='sit_toggle'){const target=window.__policy==='sit'?'stand':'sit';setTimeout(()=>window.__emitPolicy(target),30);}
else if(r.method==='robot.audio'){
if(!window.__audioSupported)error={code:-32601,message:'old firmware has no robot.audio'};
else{if(r.params.op==='play')window.__audio={...window.__audio,playing:r.params.tag||r.params.file_id,mouth:r.params.mouth,state:'playing'};if(r.params.op==='stop')window.__audio={...window.__audio,playing:null,mouth:false,state:'idle'};result={...window.__audio};}
}
else if(r.method==='system.restartRobot'){
const finish=()=>{if(dc.readyState==='open'&&dc.onmessage)dc.onmessage({data:JSON.stringify({jsonrpc:'2.0',id:r.id,...(window.__restartError?{error:window.__restartError}:{result:{accepted:true}})})+'\\n'});};
if(window.__restartHold)window.__finishRestart=finish;else setTimeout(finish,5);continue;
}
else if(r.method==='system.reboot')result={in_seconds:3};
else if(r.method==='robot.shutdown'){if(window.__powerFailure)error={code:-32000,message:'模拟：关机回复丢失'};else result={accepted:true};}
else if(r.method==='robot.calibrateServos')result=window.__servoCalibrationResult||{accepted:true};
else if(r.method==='robot.joints'){
if(!window.__servoSupported)error={code:-32601,message:'old firmware has no robot.joints'};
else{
const p=r.params;
if(window.__servoActive&&performance.now()>window.__servoExpires){window.__servoActive=false;window.__servoEnabled={};window.__health.torque_off=true;}
if(p.op==='status')result=window.__jointState();
else if(p.op==='begin'){
if(window.__servoBlockedReason)result={accepted:false,reason:window.__servoBlockedReason};
else{window.__servoActive=true;window.__servoToken='fake-servo-'+(++window.__servoCount);window.__servoSeq=0;window.__servoExpires=performance.now()+1500;result={...window.__jointState(),token:window.__servoToken};}
}else if(!window.__servoActive||p.token!==window.__servoToken||!Number.isInteger(p.seq)||p.seq<=window.__servoSeq)result={accepted:false,reason:'invalid or expired servo lease/sequence'};
else{
window.__servoSeq=p.seq;window.__servoExpires=performance.now()+1500;
if(p.op==='set'){const joint=window.__jointState().joints.find(j=>j.id===p.id);if(!joint||!Number.isFinite(p.radians)||p.radians<joint.min||p.radians>joint.max)result={accepted:false,reason:'mechanical limit'};else{window.__servoTargets[p.id]=p.radians;window.__servoEnabled[p.id]=true;window.__health.torque_off=false;result=window.__jointState();}}
else if(p.op==='release'){if(p.id!==undefined)delete window.__servoEnabled[p.id];else{window.__servoActive=false;window.__servoEnabled={};}window.__health.torque_off=Object.keys(window.__servoEnabled).length===0;result=window.__jointState();}
else if(p.op==='keepalive')result=window.__jointState();
else result={accepted:false,reason:'unknown joints operation'};
}
}
}
else if(!['robot.move','robot.stop','robot.head','robot.mouth','robot.sound','robot.enable','robot.init','robot.relax','robot.do'].includes(r.method))error={code:-32601,message:'unknown RPC'};
setTimeout(()=>{if(dc.readyState==='open'&&dc.onmessage)dc.onmessage({data:JSON.stringify({jsonrpc:'2.0',id:r.id,...(error?{error}:{result})})+'\\n'});},window.__rpcDelay[r.method]||(r.method==='robot.speech'&&Object.keys(r.params).length===0?(window.__speechDelay||4):4));
}}};window.__cameraChannel=dc;this.ondatachannel({channel:dc});setTimeout(()=>{if(this.closed)return;dc.readyState='open';dc.onopen();this.connectionState='connected';this.onconnectionstatechange();this.timer=setInterval(()=>{if(dc.onmessage&&!window.__pauseRobotTelemetry)dc.onmessage({data:JSON.stringify({jsonrpc:'2.0',method:'robot.state',params:window.__robotState()})+'\\n'});},500);},2);},2);}
close(){this.closed=true;clearInterval(this.timer);if(this.dc)this.dc.readyState='closed';}
};
window.DuckNative={send:json=>{const r=JSON.parse(json);window.__calls.push(r);let result={ok:true};
if(r.op==='phoneSpeechInfo')result={available:true,onDevice:true,engine:'vosk',languages:['zh','en']};
if(r.op==='phoneSpeechStart'){
window.__phoneRequests.push(r);window.__phoneLast=r;
if(window.__phoneError){setTimeout(()=>window.duckNativeResult({id:r.id,error:window.__phoneError}),5);return;}
window.__phonePending=r;setTimeout(()=>{if(window.__phonePending!==r)return;window.duckNativeEvent({type:'phoneSpeech',session:r.session,state:'loading'});if(!window.__phoneHoldLoading){r.ready=true;window.duckNativeEvent({type:'phoneSpeech',session:r.session,state:'listening'});}},5);return;
}
if(r.op==='phoneSpeechFinish'){
const current=window.__phonePending;
if(!current||current.session!==r.session||current.released)result={ok:true,finished:false};
else if(!current.ready){window.__phonePending=null;setTimeout(()=>window.duckNativeResult({id:current.id,error:'尚未开始录音，请重新按住'}),5);result={ok:true,finished:false};}
else{current.released=true;window.duckNativeEvent({type:'phoneSpeech',session:r.session,state:'processing'});result={ok:true,finished:true};}
}
if(r.op==='phoneSpeechCancel'&&window.__phonePending&&(!r.session||r.session===window.__phonePending.session)){
const old=window.__phonePending;window.__phonePending=null;setTimeout(()=>window.duckNativeResult({id:old.id,error:'语音识别已取消'}),5);
}
if(r.op==='bleRpc'){
if(r.method==='update.status')result={value:window.__updateStatus()};
if(r.method==='update.check')result=window.__updateCheck();
if(r.method==='update.apply'){window.__applyReply=r.id;setTimeout(()=>window.duckNativeEvent({type:'updateProgress',progress:{component:'daemon',phase:'downloading',percent:42}}),20);return;}
}
if(r.op==='loadSettings'){window.__loadingSettings++;result=JSON.parse(JSON.stringify(window.__settingsBySerial[window.__nativeSerial]||{}));}
if(r.op==='saveSettings')window.__settingsBySerial[window.__nativeSerial]=JSON.parse(JSON.stringify(r.value));
if(r.op==='appInfo')result={version:'0.1.11 UI TEST'};
if(r.op==='controlEnvelope')result={...r.body,seq:window.__controlSeq=(window.__controlSeq||0)+1,token:'fake-token'};
if(r.op==='scan'){setTimeout(()=>{window.duckNativeEvent({type:'scanResult',devices:[{address:'B',name:'远处鸭',rssi:-80},{address:'A',name:'橙子鸭',rssi:-35}].filter(d=>d.address!==window.__silentDuck)});window.duckNativeEvent({type:'scanDone'});},100);result={scanning:true};}
if(r.op==='connect'){window.__nativeSerial=window.__deviceSerial;result={host:'192.168.1.2',name:'橙子鸭',serial:window.__deviceSerial,network:{ssid:'Duck Home',ip4:'192.168.1.2'}};}
if(r.op==='wifiInfo')result={ssid:'Duck Home'};
if(r.op==='login'){window.__loginTimes.push(performance.now());window.__mode=r.mode||'web';if(window.__mode==='service')window.__voice=true;result={host:'192.168.1.2',mode:window.__mode,signallingPort:8443,networkGeneration:window.__generation=(window.__generation||0)+1};if(window.__loginHold){window.__finishLogin=()=>window.duckNativeResult({id:r.id,result});return;}}
if(r.op==='setIdentity'){window.__nativeSerial=r.serial;result={ok:true,serial:r.serial};}
if(r.op==='pickUpload'&&r.kind==='model'){
const item={id:'123456789abcdef012345678',slot:r.slot,name:'roller_v3.onnx',in_use:true};
window.__models.items=[item];window.__models.slots[r.slot]={id:item.id,path:'/models/'+r.slot+'/'+item.name};
result={ok:true,slot:r.slot,item,message:'已应用 roller_v3.onnx'};
}
if(r.op==='pickUpload'&&r.kind==='audio'){
const finish=()=>{if(window.__uploadError){window.duckNativeResult({id:r.id,error:window.__uploadError});return;}
const item={id:r.replace_id||'aaaaaaaaaaaaaaaaaaaaaaaa',name:window.__uploadName,bytes:48044,duration_s:1};
if(r.tag)window.__audioLibrary.overrides[r.tag]=item;
else if(r.replace_id)window.__audioLibrary.items=window.__audioLibrary.items.map(old=>old.id===r.replace_id?item:old);
else window.__audioLibrary.items.push(item);
window.duckNativeResult({id:r.id,result:{ok:true,item}});};
if(window.__uploadHold)window.__uploadReply=finish;else setTimeout(finish,5);return;
}
if(r.op==='request'){
if(r.path==='/api/robot/restart')throw new Error('HTTP restart was removed');
if(r.path==='/api/diagnostics')result={robot:{available:true,diagnostics_supported:true,diagnostics:[]},media:{diagnostics:[],camera:{device:'/dev/video0',present:true},microphone:{device:'hw:0',present:true},pipeline:{state:'running'}}};
if(r.path==='/api/status'){result=window.__status();window.__nativeSerial=result.serial;}
if(r.path==='/api/models')result={ok:true,...window.__models};
if(r.method==='POST'&&r.path==='/api/models/apply'){
const finish=()=>{const model=window.__models.items[0];model.in_use=!r.body.rollback;model.needs_named_path=false;window.__models.rollback_available=!r.body.rollback;
window.__models.slots[model.slot]=r.body.rollback?{path:'roller.onnx'}:{path:'/models/'+model.slot+'/'+model.name,id:model.id};
window.duckNativeResult({id:r.id,result:{ok:true,message:r.body.rollback?'板端确认已回滚':'轮滑槽配置已保存，切换轮滑模式时加载'}});};
if(window.__holdModelApply)window.__finishModelApply=finish;else setTimeout(finish,5);return;}
if(r.method==='DELETE'&&r.path.startsWith('/api/models/'))window.__models.items=window.__models.items.filter(item=>r.path!=='/api/models/'+item.id);
if(r.path==='/api/audio')result=window.__audioLibrarySupported?{ok:true,...JSON.parse(JSON.stringify(window.__audioLibrary)),playing:null}:r.audioLibrary?{supported:false,error:'当前板端不支持音频库，请更新板端 mediad'}:{ok:true,items:[],tags:['alarm','greet','inquire','peck','chirp','coo','laugh','wheee'],playing:null};
if(r.method==='DELETE'&&r.path.startsWith('/api/audio/')){const target=r.path.split('/').pop();if(r.path.includes('/overrides/'))delete window.__audioLibrary.overrides[target];else window.__audioLibrary.items=window.__audioLibrary.items.filter(item=>item.id!==target);}
if(r.path==='/api/detection')result={ok:true,enabled:false,hz:2};
if(r.path==='/api/voice'){window.__voice=r.body.enabled;result={ok:true,voice:{enabled:window.__voice,running:window.__voice}};}
if(r.path==='/api/control'&&r.body.kind==='mode'){setTimeout(()=>{window.__driveMode=r.body.mode;},200);result={ok:true,mode_switch:{accepted:true,target:r.body.mode}};}
else if(r.path==='/api/control'){if(r.body.kind==='release')window.__stopLatched=false;if(r.body.kind==='stop')window.__stopLatched=true;result={ok:true,control:{stop_latched:window.__stopLatched}};}
if(r.path==='/api/system/power')result={ok:true,accepted:true,action:r.body.action};
}
setTimeout(()=>{if(r.op==='loadSettings')window.__loadingSettings--;window.duckNativeResult({id:r.id,result});},r.op==='loadSettings'?window.__settingsReadDelay||5:5);
}};
`;

async function waitFor(expression, message, timeout = 4500) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (await evaluate(expression)) return;
    await sleep(50);
  }
  assert.fail(message);
}

async function rustSe9Cases() {
  const button = id => "document.getElementById('" + id + "')";
  const click = async id => { await evaluate(button(id) + '.click()'); await sleep(180); };
  const visibleIds = () => evaluate("[...document.querySelectorAll('.servo-row')].filter(r=>r.offsetWidth).map(r=>+r.dataset.servoId)");
  const play = async tag => {
    await evaluate("window.__rpcCalls=[];document.querySelector('.sound-entry[data-tag=" + tag + "] .audio-play').click()");
    await sleep(200);
    const calls = await evaluate("window.__rpcCalls.filter(r=>r.method==='robot.audio'&&r.params.op==='play'||['robot.mouth','robot.enable'].includes(r.method))");
    assert.deepEqual(calls.map(r=>[r.method,r.params]), [['robot.audio',{op:'play',tag,mouth:true}]]);
    await click('stopAudio');
    assert.equal(await evaluate("window.__audio.state"), 'idle');
  };
  assert.match(await evaluate(button('duckEdition') + '.textContent'), /Rust/);
  assert.equal((await visibleIds()).length, 15);
  await evaluate(`window.__se9=true;window.__servoSupported=true;window.__esp32=true;window.__deviceSerial='AABBCCDDEEFF';
    window.__driveMode='roller';window.__models.slots.roller={path:'rollerse9_v1.0'};window.__audioSupported=true;
    window.__audio.mouth_idle=true;window.__netStatus=window.__health.network={state:'connected',ssid:'Duck Home',
    ip4:'192.168.1.2',rssi_dbm:-65,signal:70};window.__rpcCalls=[];document.getElementById('lanConnect').click()`);
  await waitFor("document.body.classList.contains('se9') && !document.getElementById('shakeHead').disabled", 'SE9 login');
  assert.deepEqual(await visibleIds(), [20,21,22,31,32,34,10,11,12]);
  assert.ok(await evaluate("document.getElementById('chatCard').hidden && document.getElementById('phoneChatControls').hidden"));
  assert.equal(await evaluate("window.__rpcCalls.some(r=>r.method==='voice.chat')"), false, 'SE9 never receives XiaoZhi RPCs');
  await evaluate("window.__health.network={...window.__netStatus,rssi_dbm:-55,signal:90};document.querySelector('.joysticks').scrollIntoView({block:'start'})");
  await waitFor(button('duckWifiSignal') + ".textContent==='-55 dBm · 90%'", 'SE9 refresh');
  for (const id of ['systemWifiSignal','dialogDuckWifiSignal'])
    assert.equal(await evaluate(button(id) + '.textContent'), '-55 dBm · 90%');
  await screenshot('se9-control');
  for (const id of ['openMouth','closeMouth','shakeHead','nodHead']) await click(id);
  assert.deepEqual(await evaluate("window.__rpcCalls.filter(r=>['robot.mouth','robot.do'].includes(r.method)).map(r=>r.params)"),
    [{open:1},{open:0},{skill:'shake'},{skill:'nod'}]);
  await evaluate("document.querySelector('.bottom-nav [data-tab=features]').click();document.getElementById('builtinAudio').scrollIntoView({block:'center'})");
  await sleep(300);
  await screenshot('se9-audio');
  assert.equal(await evaluate("document.querySelectorAll('#builtinAudio .audio-play').length"), 8);
  await play('greet');
  await evaluate("window.__emitPolicy('none')");
  await waitFor(button('nodHead') + '.disabled', 'limp head block');
  assert.ok(await evaluate(button('audioMouth') + '.checked'));
  await play('chirp');
  await evaluate('delete window.__audio.mouth_idle');
  await click('refreshSystem');
  assert.ok(await evaluate(button('audioMouth') + '.disabled && !' + button('audioMouth') + '.checked'), '0.6.15 limp');
  await evaluate(`window.__esp32=window.__se9=window.__voice=false;window.__deviceSerial='rust-15';window.__driveMode='walk';
    delete window.__models.slots.roller;delete window.__health.network;window.__netStatus={state:'connected',signal:42};
    window.__audio.file_audio=window.__audio.builtin_overrides=window.__audioLibrarySupported=true;
    document.getElementById('lanConnect').click()`);
  await waitFor("document.getElementById('duckEdition').textContent.includes('Rust') && !document.getElementById('uploadAudio').disabled", 'Rust library restored');
  assert.equal(await evaluate(button('duckWifiSignal') + '.textContent'), '42%');
  await play('greet');
  await evaluate("document.querySelector('.bottom-nav [data-tab=control]').click();document.querySelector('.drive-mode').scrollIntoView({block:'start'})");
  await sleep(300);
  assert.equal((await visibleIds()).length, 15);
  assert.ok(await evaluate("document.getElementById('driveWalk').offsetWidth && document.getElementById('quickShutdown').offsetWidth && document.querySelector('#actionGrid .action-button')!==null"));
  assert.equal(await evaluate(button('shakeHead') + '.offsetWidth'), 0);
  await screenshot('rust-control');
  assert.deepEqual(await evaluate('window.__errors'), []);
  console.log('PASS Rust → SE9 → Rust, 15/9/15 servos, actions, Wi-Fi, linked audio, 0.6.15 fallback and Rust library. Screenshots: ' + output);
}

async function esp32Cases() {
  await evaluate(`window.__esp32=true;window.__deviceSerial='AABBCCDDEEFF';window.__driveMode='roller';
    window.__models.slots.roller={path:'rollerse_v1.0'};document.getElementById('lanConnect').click()`);
  await waitFor(`document.getElementById('connectionLabel').textContent==='已连接'&&!document.getElementById('voiceToggle').checked`, 'ESP32 login');
  await sleep(180);
  const pad = await evaluate(`(()=>{
    const p=document.getElementById('movePad');p.scrollIntoView({block:'center'});
    const b=p.getBoundingClientRect();window.__cameraPeer.dc.ordered=true;
    window.__rpcCalls=[];return {x:b.x+b.width/2,y:b.y+b.height*.2,id:1}
  })()`);
  const touch = (type,points) => cdp('Input.dispatchTouchEvent',{type,touchPoints:points});
  const moves = () => evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.move').map(r=>r.params.vx)`);
  await touch('touchStart',[pad]); await sleep(2200);
  const traffic = await evaluate(`window.__rpcCalls.map(r=>r.method)`);
  assert.ok(traffic.includes('robot.health'));
  assert.deepEqual(traffic.filter(m=>!['robot.move','robot.health'].includes(m)),[]);
  assert.ok((await moves()).length >= 18);
  await evaluate(`window.__rpcDelay['robot.move']=700`);
  await waitFor(`document.getElementById('manualStatus').textContent.includes('正在归零')`, 'missing replies must cause zero');
  assert.equal((await moves()).at(-1),0);
  await sleep(450);
  assert.equal(await evaluate(`document.getElementById('movePad').getAttribute('aria-valuetext')`),'已回中');
  await touch('touchEnd',[]); await sleep(400);
  assert.equal((await moves()).at(-1),0);
  await evaluate(`window.__rpcCalls=[];window.__rpcDelay['robot.move']=550`);
  await touch('touchStart',[pad]); await sleep(350);
  await evaluate(`window.__rpcDelay['robot.move']=60`);
  await waitFor(`document.getElementById('manualStatus').textContent.includes('滑动继续')`, 'zero acknowledgement allows a fresh drag');
  await sleep(500);
  assert.equal((await moves()).at(-1),0,'late replies and a stationary touch cannot resume');
  await touch('touchMove',[{...pad,y:pad.y+85}]); await sleep(200);
  assert.ok((await moves()).at(-1)<0,'only the new direction may be sent');
  await touch('touchEnd',[]); await sleep(60);
  assert.equal((await moves()).at(-1),0);
  assert.deepEqual(await evaluate('window.__errors'),[]);
  console.log('PASS: ESP32 steering uses only motion and health, missing acknowledgements zero the stick, fresh drag required after confirmed zero.');
}

async function joystickCases() {
  await evaluate(`window.__voice=false;document.getElementById('refreshSystem').click()`);
  await waitFor(`!document.getElementById('voiceToggle').checked`, 'Voice must be off before steering');
  const pad = await evaluate(`(()=>{
    const p=document.getElementById('movePad');p.scrollIntoView({block:'center'});
    const b=p.getBoundingClientRect();window.__cameraPeer.dc.ordered=true;
    window.__rpcCalls=[];window.__speechDelay=3000;
    return {x:b.x+b.width/2,y:b.y+b.height*.2,id:1}
  })()`);
  const moves = () => evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.move').map(r=>r.params.vx)`);
  await cdp('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[pad]});
  await sleep(90);
  assert.ok((await moves()).some(v=>v>0), 'First touch must send motion without a speech check');
  await cdp('Input.dispatchTouchEvent',{type:'touchMove',touchPoints:[{...pad,y:pad.y+85}]});
  await waitFor(`window.__rpcCalls.some(r=>r.method==='robot.move'&&r.params.vx<0)`, 'Reverse while held');
  const initial = (await moves()).length;
  await evaluate(`window.__rpcDelay['robot.move']=180`);
  await sleep(2200);
  const held = (await moves()).slice(initial);
  assert.ok(held.length>=18 && held.every(v=>v<0), 'Steering must stay responsive with delayed replies');
  assert.equal(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.speech').length`),0,'No speech queries during touch, including status polls');
  assert.ok(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.health')`));
  await cdp('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
  await sleep(45);
  assert.equal((await moves()).at(-1),0,'Release must not wait for a move acknowledgement');
  await sleep(300);
  assert.equal((await moves()).at(-1),0);
  assert.deepEqual(await evaluate('window.__errors'),[]);
  console.log('PASS: first touch, reversal, zero speech queries and immediate zero. Samples in 2200 ms:',held.length);
}

async function timedMotionCases() {
  const titles = () => evaluate(`Array.from(document.querySelectorAll('#actionGrid strong'), element=>element.textContent)`);
  const doCalls = () => evaluate(`window.__rpcCalls.filter(call=>call.method==='robot.do').map(call=>call.params.skill)`);
  const clickAction = name => evaluate(`[...document.querySelectorAll('#actionGrid button')].find(button=>button.querySelector('strong').textContent==='${name}').click()`);
  const buttonHidden = () => evaluate(`document.getElementById('stopTimedMotion').hidden`);
  await evaluate(`document.querySelector('#actionPagination button:last-child').click()`);
  assert.deepEqual(await titles(), ['翻滚'], 'An old 8080 board must keep its five standard actions');
  assert.equal(await buttonHidden(), true);

  await evaluate(`window.__models.slots.handstand={path:'/handstand.onnx'};
    window.__models.slots.hop_stable={path:'/hop_stable.onnx'};
    window.__voice=false;window.__timedMotions=true;
    document.getElementById('lanConnect').click();`);
  await waitFor(`!document.getElementById('stopTimedMotion').hidden`, '8080 board must advertise available extra motions');
  await evaluate(`document.querySelector('#actionPagination button:last-child').click();window.__rpcCalls=[];`);
  assert.deepEqual(await titles(), ['翻滚', '倒立', '跳跃']);
  assert.deepEqual(await evaluate(`[...document.querySelectorAll('#modelSlot option')].map(option=>option.value).filter(slot=>['handstand','hop_stable'].includes(slot))`), []);

  await clickAction('倒立');
  await waitFor(`document.getElementById('timedMotionStatus').textContent.includes('头朝下')`, 'Handstand setup instructions follow board telemetry');
  await waitFor(`window.__rpcCalls.filter(call=>call.method==='robot.move').length>=2`, 'A neutral heartbeat must maintain the action');
  assert.deepEqual(await doCalls(), ['handstand']);
  assert.ok(await evaluate(`window.__rpcCalls.filter(call=>call.method==='robot.move').every(call=>Object.values(call.params).every(value=>value===0))`));
  await evaluate(`window.__emitPolicy('handstand')`);
  assert.match(await evaluate(`document.getElementById('timedMotionStatus').textContent`), /倒立中/);
  await evaluate(`document.getElementById('stopTimedMotion').click()`);
  await waitFor(`window.__rpcCalls.filter(call=>call.method==='robot.stop').length===1&&document.getElementById('timedMotionStatus').hidden`, 'Nearby Stop cancels handstand');

  await clickAction('跳跃');
  await waitFor(`document.getElementById('timedMotionStatus').textContent.includes('跳跃中')`, 'Jump state follows board telemetry');
  assert.deepEqual(await doCalls(), ['handstand', 'hop_stable']);
  await evaluate(`window.dispatchEvent(new Event('blur'))`);
  await waitFor(`window.__rpcCalls.filter(call=>call.method==='robot.stop').length===2`, 'Leaving the foreground cancels hop');
  assert.deepEqual(await evaluate(`window.__errors`), []);
  console.log('PASS: APP 8080 handstand/hop buttons, model capability, neutral heartbeat, live status, Stop, and background cancellation.');
}

async function rollerCases() {
  for (const transport of ['web', 'service']) {
    await evaluate(`window.__driveMode='walk';window.__serviceHandshake=false;document.getElementById('connectionMode').value='${transport}';document.getElementById('lanConnect').click()`);
    await sleep(500);
    await evaluate(`window.__voice=false;document.getElementById('refreshSystem').click()`);
    await waitFor(`!document.getElementById('driveRoller').disabled`, 'roller button should be ready');
    await evaluate(`window.__calls=[];window.__rpcCalls=[];document.getElementById('driveRoller').click()`);
    await sleep(90);
    assert.match(await evaluate(`document.getElementById('driveModeStatus').textContent`), /等待模型加载/);
    assert.match(await evaluate(`document.getElementById('driveModeCurrent').textContent`), /行走/);
    await waitFor(`document.getElementById('driveModeStatus').textContent.includes('已切换为轮滑')`, `${transport}: must confirm actual roller mode`);
    assert.match(await evaluate(`document.getElementById('driveModeCurrent').textContent`), /轮滑/);
    if (transport === 'web') assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>['robot.stop','robot.setMode'].includes(r.method)).map(r=>[r.method,r.params])`), [['robot.stop',{}],['robot.setMode',{mode:'roller'}]]);
    else assert.deepEqual(await evaluate(`window.__calls.filter(r=>r.path==='/api/control'&&r.body.kind==='mode').map(r=>r.body)`), [{kind:'mode',mode:'roller'}]);
    await evaluate(`document.getElementById('driveModeCurrent').scrollIntoView({block:'center'})`);
    await screenshot(`0.1.16-roller-${transport}`);
    assert.equal(await evaluate(`document.documentElement.scrollWidth`),390);
    await evaluate(`document.getElementById('driveWalk').click()`);
    await waitFor(`document.getElementById('driveModeStatus').textContent.includes('已切换为行走')`, 'must switch back to walk');
  }
  await evaluate(`document.getElementById('connectionMode').value='web';document.getElementById('lanConnect').click()`); await sleep(500);
  await evaluate(`window.__modeRefused=true;document.getElementById('driveRoller').click()`);
  await waitFor(`document.getElementById('driveModeStatus').textContent.includes('切换未确认')`, 'a refusal must be visible');
  assert.match(await evaluate(`document.getElementById('driveModeCurrent').textContent`), /行走/);
  assert.deepEqual(await evaluate(`window.__errors`), []);
  console.log('PASS: APP roller/walk controls on web + service, actual mode confirmation, refusal and mobile layout.');
  console.log('Screenshots: ' + output);
}

async function robotRestartCases() {
  const restartCalls = () => evaluate(`window.__rpcCalls.filter(r=>r.method==='system.restartRobot')`);
  const message = () => evaluate(`document.getElementById('standUpStatus').textContent`);
  const click = () => evaluate(`document.getElementById('restartRobot').click()`);
  async function connect(mode) {
    await evaluate(`window.__health.healthy=true;window.__health.imu.ready=true;window.__serviceHandshake=true;document.getElementById('connectionMode').value='${mode}';document.getElementById('lanConnect').click()`); await sleep(450);
    assert.equal(await evaluate(`document.getElementById('connectionLabel').textContent`), '已连接');
    assert.equal(await evaluate(`window.__cameraChannel.readyState`), 'open');
  }
  for (const mode of ['web', 'service']) {
    await connect(mode);
    await evaluate(`window.__calls=[];window.__rpcCalls=[];window.__restartHold=true;window.__health.healthy=false;window.__health.imu.ready=false;document.getElementById('restartRobot').click();document.getElementById('restartRobot').click();document.querySelector('[data-control="enable"]').click();document.getElementById('openMouth').click()`); await sleep(80);
    assert.equal((await restartCalls()).length, 1, `${mode}: repeated clicks submit only once`);
    const request = (await restartCalls())[0];
    assert.deepEqual(request, {jsonrpc:'2.0', id:request.id, method:'system.restartRobot', params:{}});
    assert.equal(await evaluate(`document.getElementById('restartRobot').disabled`), true);
    assert.equal(await evaluate(`document.querySelector('[data-control="enable"]').disabled`), true);
    assert.equal(await evaluate(`window.__rpcCalls.some(r=>['robot.init','robot.enable','robot.mouth','system.reboot'].includes(r.method))`), false);
    assert.equal(await evaluate(`window.__calls.some(r=>r.path==='/api/robot/restart'||r.path==='/api/control'&&['init','enable'].includes(r.body.kind))`), false);
    assert.equal(await evaluate(`window.__cameraChannel.readyState`), 'open', 'The channel must remain open until its JSON-RPC reply');
    await evaluate(`window.__reconnectStart=performance.now();window.__loginTimes=[];window.__finishRestart();window.__restartHold=false`); await sleep(80);
    assert.match(await message(), /重启请求已提交/);
    assert.notEqual(await evaluate(`document.getElementById('connectionLabel').textContent`), '已连接');
    assert.equal(await evaluate(`document.getElementById('restartRobot').disabled`), true, 'A disconnected transport cannot submit another restart');
    await click(); await sleep(80); assert.equal((await restartCalls()).length, 1);
    assert.equal(await evaluate(`window.__calls.some(r=>r.op==='login')`), false, 'Reconnection waits two seconds after the restart response');
    await waitFor(`document.getElementById('connectionLabel').textContent==='已连接'&&window.__cameraChannel.readyState==='open'&&!document.getElementById('restartRobot').disabled`, `${mode}: initialization must reconnect automatically and finish login before the next command`);
    assert.equal(await evaluate(`window.__calls.filter(r=>r.op==='login').length`), 1);
    assert.ok(await evaluate(`window.__loginTimes[0]-window.__reconnectStart>=1900`), 'The first attempt waits two seconds');
    assert.equal(await evaluate(`window.__calls.some(r=>['scan','connect'].includes(r.op))`), false, 'Recovery must not need BLE discovery');
    assert.equal(await evaluate(`window.__rpcCalls.some(r=>['robot.init','robot.enable','robot.mouth','robot.do'].includes(r.method)||r.method==='robot.move'&&(r.params.vx||r.params.vy||r.params.vyaw))`), false, 'Recovery cannot replay movement');
    assert.equal((await restartCalls()).length, 1, 'Reconnect does not resubmit initialization');
    // The connection label can turn green while login still refreshes settings.
    await waitFor(`!document.getElementById('restartRobot').disabled`, `${mode}: restart button usable after login completes`);
    await evaluate(`window.__rpcCalls=[];window.__calls=[];window.__restartError={code:-32601,message:'unknown method'}`);
    await click(); await sleep(80);
    assert.equal((await restartCalls()).length, 1);
    assert.match(await message(), /更新 mediad、configd/);
    assert.match(await message(), /不会自动重发/);
    await sleep(150);
    assert.equal((await restartCalls()).length, 1, 'A failed restart is not retried');
    assert.equal(await evaluate(`window.__calls.some(r=>r.path==='/api/robot/restart')`), false, 'A rejected RPC cannot fall back to HTTP');
    await evaluate(`window.__restartError=null`);
    await connect(mode);
    await evaluate(`window.__rpcCalls=[];window.__calls=[];window.__restartHold=true;document.getElementById('restartRobot').click()`); await sleep(40);
    await evaluate(`window.__cameraChannel.readyState='closed';window.__cameraChannel.onclose();window.__restartHold=false`); await sleep(100);
    assert.match(await message(), /重启未确认.*不会自动重发/);
    assert.equal((await restartCalls()).length, 1, 'Lost reply is not retried');
    assert.equal(await evaluate(`window.__calls.some(r=>r.op==='login'||r.path==='/api/robot/restart')`), false);
    await waitFor(`document.getElementById('connectionLabel').textContent==='已连接'&&window.__cameraChannel.readyState==='open'`, `${mode}: a lost reply still recovers the connection`);
    assert.equal((await restartCalls()).length, 1, 'A lost reply never replays the restart request');
  }
  await evaluate(`window.__serviceHandshake=false;window.__calls=[];window.__rpcCalls=[];window.__healthError={code:-32000,message:'robotd unavailable'};document.getElementById('connectionMode').value='web';document.getElementById('lanConnect').click()`); await sleep(450);
  assert.notEqual(await evaluate(`document.getElementById('connectionLabel').textContent`), '已连接', 'A failed robotd handshake must not show a healthy control connection');
  assert.equal(await evaluate(`window.__cameraChannel.readyState`), 'open', 'Keep the live mediad channel when only robotd status is unavailable');
  assert.equal(await evaluate(`document.getElementById('restartRobot').disabled`), false, 'Recovery must remain usable after robotd status handshake failure');
  assert.equal(await evaluate(`window.__calls.some(r=>r.op==='releaseNetwork')`), false, 'Retain the selected Wi-Fi route for recovery');
  await click(); await sleep(100);
  assert.equal((await restartCalls()).length, 1);
  assert.match(await message(), /重启请求已提交/);
  assert.equal(await evaluate(`window.__calls.some(r=>r.path==='/api/robot/restart')`), false);
  await evaluate(`window.__healthError=null`);
  await evaluate(`window.__serviceHandshake=false;window.__health.healthy=true;window.__health.imu.ready=true;window.__voice=false;document.getElementById('connectionMode').value='web';document.getElementById('lanConnect').click()`); await sleep(450);
  assert.equal(await evaluate(`document.getElementById('connectionLabel').textContent`), '已连接');
  assert.deepEqual(await evaluate(`window.__errors`), []);
  await evaluate(`window.__calls=[];window.__rpcCalls=[]`);
  console.log('PASS: web/service initialization uses one JSON-RPC restart, waits for its reply, reconnects after two seconds without BLE discovery or replay, and never falls back to HTTP.');
}

async function servoCalibrationCases() {
  const click = () => evaluate(`document.getElementById('calibrateServos').click()`);
  const calls = () => evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.calibrateServos')`);
  assert.equal(await evaluate(`document.querySelector('#page-control #calibrateServos')`), null);
  await evaluate(`document.querySelector('.bottom-nav [data-tab="features"]').click();window.__servoSupported=true;window.__health.torque_off=false;document.getElementById('refreshServos').click();document.getElementById('refreshSystem').click()`);
  assert.equal(await evaluate(`!!document.querySelector('#page-features.active #calibrateServos.danger')`), true);
  await waitFor(`!document.getElementById('calibrateServos').disabled&&document.getElementById('voiceToggle').checked`, '语音开关和旧卸力标志不决定是否可提交校零');
  await evaluate(`window.confirm=message=>{window.__servoConfirm=message;return false;};`);
  await click();
  await waitFor(`window.__servoConfirm?.includes('官方零位')`, '校零需要确认已手摆到官方零位');
  assert.deepEqual(await calls(), []);

  await evaluate(`window.confirm=()=>true;window.__rpcDelay['robot.calibrateServos']=400;document.getElementById('calibrateServos').click()`);
  await waitFor(`document.getElementById('calibrateServos').disabled&&document.getElementById('servoCalibrationStatus').textContent.includes('正在校零')`, '校零期间按钮应禁用');
  await click();
  await waitFor(`document.getElementById('servoCalibrationStatus').textContent.includes('15 颗舵机校零完成')`, '收到板端确认才显示完成');
  const [request] = await calls();
  assert.deepEqual(await calls(), [{ jsonrpc: '2.0', id: request.id, method: 'robot.calibrateServos' }]);

  await waitFor(`!document.getElementById('calibrateServos').disabled`, '校零后应恢复实时读数');
  await evaluate(`window.__servoCalibrationResult={accepted:false,reason:'已确认 4/15 颗。ID 14 未确认'};document.getElementById('calibrateServos').click()`);
  await waitFor(`document.getElementById('servoCalibrationStatus').textContent.includes('ID 14 未确认')`, '部分失败应保留板端原因');
  assert.equal((await calls()).length, 2);
  assert.equal(await evaluate(`window.__rpcCalls.some(r=>['robot.init','robot.enable','robot.mouth'].includes(r.method)||r.method==='robot.joints'&&r.params.op==='set')`), false);
  assert.deepEqual(await evaluate(`window.__errors`), []);
  console.log('PASS: APP calibration uses board admission and pose confirmation, sends one RPC, and displays verified success or partial failure.');
}

async function modelLibraryCases() {
  const click = async selector => { await evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`); await sleep(150); };
  await click('.bottom-nav [data-tab="settings"]');
  assert.equal(await evaluate("document.querySelector('#uploadModel').disabled"), true);
  assert.equal(await evaluate("document.querySelector('#extensionNotice').hidden"), false);
  await evaluate(`window.__models.models_manage=true;window.__models.slots.roller={path:'roller.onnx'};window.__models.slots.walk={path:'/models/walk/walk_v2.14.onnx'};window.__models.loaded={walk:'walk_v2.14.onnx'};window.__models.loaded_mode='walk';window.__calls=[];window.confirm=()=>true`);
  await click('#refreshModels');
  assert.equal(await evaluate("document.querySelector('#modelPinField').hidden"), false);
  assert.equal(await evaluate("document.querySelector('#extensionNotice').hidden"), true);
  assert.equal(await evaluate("document.querySelector('#loadedModelFile').textContent"), 'walk_v2.14.onnx');
  assert.equal(await evaluate("document.querySelector('#configuredModelFile').textContent"), 'walk_v2.14.onnx');
  assert.equal(await evaluate("document.querySelector('#trainingInfo').textContent.includes(window.__models.training)"), false);
  await evaluate("document.querySelector('#modelSlot').value='roller';document.querySelector('#modelSlot').onchange()");
  assert.equal(await evaluate("document.querySelector('#loadedModelFile').textContent"), '切换到轮滑模式时加载');
  await click('#uploadModel');
  assert.equal(await evaluate(`window.__calls.some(r=>r.op==='pickUpload'&&r.kind==='model'&&r.slot==='roller'&&r.modelPin==='000000')`), true);
  await waitFor("document.querySelector('#configuredModelFile').textContent==='roller_v3.onnx'", 'Upload applies immediately');
  assert.equal(await evaluate("document.querySelector('#modelResult').textContent"), '已应用 roller_v3.onnx');
  assert.equal(await evaluate("window.__calls.filter(r=>r.path==='/api/models/apply').length"), 0);
  await evaluate(`window.__models.items=[{id:'0123456789abcdef01234567',slot:'roller',name:'test.onnx'}];document.querySelector('#modelPin').value='021234'`);
  await click('#refreshModels');
  await evaluate("window.__holdModelApply=true;window.__modelConfirms=[];window.confirm=text=>{window.__modelConfirms.push(text);return false;}");
  await click('#modelList button');
  assert.equal(await evaluate(`window.__calls.some(r=>r.path==='/api/models/apply'&&r.body.slot==='roller'&&r.modelPin==='021234'&&r.modelLibrary===true)`), true);
  assert.match(await evaluate("document.querySelector('#modelResult').textContent"), /正在应用 test\.onnx/);
  await click('#modelList button');
  assert.equal(await evaluate("window.__calls.filter(r=>r.path==='/api/models/apply').length"), 1);
  assert.equal(await evaluate("document.querySelector('[data-control=enable]').disabled"), true);
  assert.equal(await evaluate("document.querySelector('[data-control=relax]').disabled"), false);
  await evaluate('window.__finishModelApply();window.__holdModelApply=false');
  await waitFor("document.querySelector('#modelResult').textContent.includes('切换轮滑模式时加载')", 'Show board-reported pending slot load');
  assert.equal(await evaluate("document.querySelector('#configuredModelFile').textContent"), 'test.onnx');
  assert.equal(await evaluate("document.querySelector('#modelList .destructive').disabled"), true);
  assert.equal(await evaluate("document.querySelector('#modelList button').disabled"), true);
  await evaluate("Object.assign(window.__models.items[0],{name:'walking_2.14.onnx',needs_named_path:true});window.__models.slots.roller.path='/old/'+window.__models.items[0].id+'.onnx'");
  await click('#refreshModels');
  assert.equal(await evaluate("document.querySelector('#configuredModelFile').textContent"), 'walking_2.14.onnx');
  assert.equal(await evaluate("document.querySelector('#modelList button').textContent"), '使用原文件名');
  assert.equal(await evaluate("document.querySelector('#modelList .destructive').disabled"), true);
  await click('#modelList button');
  assert.deepEqual(await evaluate("window.__modelConfirms"), []);
  assert.equal(await evaluate("document.querySelector('#modelList button').disabled"), true);
  assert.equal(await evaluate("document.querySelector('#modelList button').textContent"), '已应用');
  await click('#rollbackModel');
  assert.match(await evaluate("document.querySelector('#modelResult').textContent"), /板端确认已回滚/);
  assert.equal(await evaluate("document.querySelector('#configuredModelFile').textContent"), 'roller.onnx');
  await evaluate("window.confirm=()=>true");
  await click('#modelList .destructive');
  assert.equal(await evaluate("window.__models.items.length"), 0);
  assert.equal(await evaluate(`window.__calls.some(r=>r.method==='GET'&&'modelPin' in r)`), false);
  assert.deepEqual(await evaluate('window.__errors'), []);
  await evaluate(`window.__models.items=[{id:'0123456789abcdef01234567',slot:'roller',name:'old-duck.onnx'}];window.__holdModelApply=true;`);
  await click('#refreshModels');
  await click('#modelList button');
  await evaluate("document.querySelector('#hostInput').value='192.168.1.121'");
  await click('#lanConnect');
  await waitFor("document.querySelector('#connectionLabel').textContent==='已连接'", 'Reconnect to second fake duck');
  await evaluate('window.__finishModelApply()');
  await sleep(100);
  assert.equal(await evaluate("document.querySelector('#modelResult').textContent"), '');
  assert.equal(await evaluate("document.querySelector('#modelPin').value"), '');
  console.log('PASS: 8080 ONNX capabilities, PIN, roller upload, apply, rollback and protected deletion.');
}

async function audioLibraryCases() {
  const click = async selector => { await evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`); await sleep(160); };
  const disabled = selector => evaluate(`document.querySelector(${JSON.stringify(selector)}).disabled`);
  const tag = '[data-tag="greet"]';
  await click('.bottom-nav [data-tab="features"]');
  assert.equal(await disabled('#uploadAudio'), true);
  assert.match(await evaluate(`document.getElementById('audioLibraryHint').textContent`), /更新板端/);
  assert.equal(await evaluate(`document.querySelectorAll('#builtinAudio .audio-manage:not(:disabled)').length`), 0);
  await evaluate(`window.__voice=false;window.__audioSupported=true;window.__audio.file_audio=true;window.__audio.builtin_overrides=true;window.__audioLibrarySupported=true;window.__confirmAnswer=true;window.__confirmations=[];window.confirm=text=>{window.__confirmations.push(text);return window.__confirmAnswer;}`);
  await click('#refreshAudioLibrary'); await click('#refreshSystem');
  assert.equal(await disabled('#uploadAudio'), false);
  assert.equal(await disabled(`${tag} .audio-manage`), false);
  assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.audio'&&r.params.op!=='status')`), false, 'Capability discovery cannot start playback');
  await evaluate(`window.__confirmAnswer=false;window.__calls=[]`);
  await click(`${tag} .audio-manage`);
  assert.equal(await evaluate(`window.__calls.some(r=>r.op==='pickUpload')`), false, 'Declining target confirmation must not open picker');
  await evaluate(`window.__confirmAnswer=true;window.__uploadName='welcome <img src=x onerror=alert(1)>.wav';window.__uploadHold=true;window.__calls=[];window.__rpcCalls=[]`);
  await click(`${tag} .audio-manage`);
  assert.deepEqual(await evaluate(`window.__calls.filter(r=>r.op==='pickUpload').map(({kind,tag,replace_id})=>({kind,tag,...(replace_id?{replace_id}:{})}))`), [{kind:'audio',tag:'greet'}]);
  assert.match(await evaluate(`window.__confirmations.at(-1)`), /打招呼/);
  assert.equal(await disabled('#uploadAudio'), true, 'One pending upload disables competing mutations');
  assert.match(await evaluate(`document.getElementById('audioLibraryHint').textContent`), /上传/);
  await evaluate(`window.__uploadReply();window.__uploadHold=false`); await sleep(180);
  assert.equal(await evaluate(`document.querySelectorAll('#builtinAudio img').length`), 0, 'User filenames stay plain text');
  assert.match(await evaluate(`document.querySelector(${JSON.stringify(tag)}).textContent`), /welcome.*恢复内置/);
  assert.match(await evaluate(`document.getElementById('toast').textContent`), /打招呼.*已替换/);
  assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.audio'&&r.params.op!=='status'||r.method==='robot.mouth')`), false, 'Replacing files must not play or move mouth');
  assert.ok(await evaluate("document.getElementById('audioMouth').checked"));
  await click(`${tag} .audio-play`);
  assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.audio'&&r.params.op==='play').map(r=>r.params)`), [{op:'play',tag:'greet',mouth:true}]);
  await click('#stopAudio');
  await click(`${tag} .audio-restore`);
  assert.equal(await evaluate(`window.__audioLibrary.overrides.greet===undefined`), true);
  assert.match(await evaluate(`document.querySelector(${JSON.stringify(tag)}).textContent`), /内置声音/);
  assert.equal(await evaluate(`window.__calls.filter(r=>r.method==='DELETE'&&r.path==='/api/audio/overrides/greet'&&r.audioLibrary===true).length`), 1);
  await evaluate(`window.__uploadName='first.wav';window.__calls=[]`); await click('#uploadAudio');
  const id = await evaluate(`window.__audioLibrary.items[0].id`);
  assert.equal(id, 'a'.repeat(24));
  await evaluate(`window.__uploadName='replacement.wav';window.__calls=[]`);
  await click('#audioList .audio-manage');
  assert.deepEqual(await evaluate(`window.__calls.filter(r=>r.op==='pickUpload').map(({kind,replace_id})=>({kind,replace_id}))`), [{kind:'audio',replace_id:id}]);
  assert.match(await evaluate(`window.__confirmations.at(-1)`), /first.wav/);
  assert.equal(await evaluate(`window.__audioLibrary.items.length`), 1);
  assert.equal(await evaluate(`window.__audioLibrary.items[0].id`), id, 'Replacement keeps stable file ID');
  assert.match(await evaluate(`document.getElementById('audioList').textContent`), /replacement.wav/);
  await click('#audioMouth'); await click('#refreshAudioLibrary');
  await evaluate(`window.__rpcCalls=[]`); await click('#audioList .audio-file-play');
  assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.audio'&&r.params.op==='play').map(r=>r.params)`), [{op:'play',file_id:id,mouth:false}]);
  await click('#stopAudio');
  await evaluate(`window.__uploadError='已取消文件选择'`); await click('#audioList .audio-manage');
  assert.equal(await evaluate(`window.__audioLibrary.items[0].name`), 'replacement.wav');
  assert.match(await evaluate(`document.getElementById('toast').textContent`), /取消/);
  await evaluate(`window.__uploadError='正在播放该文件，请先停止播放'`); await click('#audioList .audio-manage');
  assert.equal(await evaluate(`window.__audioLibrary.items[0].name`), 'replacement.wav');
  assert.match(await evaluate(`document.getElementById('toast').textContent`), /先停止/);
  await evaluate(`window.__uploadError='';delete window.__audio.file_audio`); await click('#refreshAudioLibrary');
  assert.equal(await disabled('#uploadAudio'), true, 'New mediad with old robotd cannot claim file playback support');
  assert.equal(await disabled('#audioList .audio-file-play'), true);
  assert.match(await evaluate(`document.getElementById('audioLibraryHint').textContent`), /更新板端/);
  await evaluate(`window.__audio.file_audio=true`); await click('#refreshAudioLibrary');
  await click('#audioList .destructive'); assert.equal(await evaluate(`window.__audioLibrary.items.length`), 0);
  await evaluate(`window.__uploadName='custom-chirp.wav'`); await click('[data-tag="chirp"] .audio-manage');
  await evaluate(`document.getElementById('uploadAudio').closest('article').scrollIntoView({block:'start'})`);
  await screenshot('audio-library-replacements');
  await evaluate(`window.__uploadHold=true;window.__uploadName='cancelled-old-duck.wav'`); await click('#uploadAudio');
  await evaluate(`document.getElementById('disconnectDevice').click()`); await sleep(150);
  await evaluate(`window.__uploadError='连接已切换，上传已取消';window.__uploadReply();window.__uploadHold=false`); await sleep(100);
  assert.notEqual(await evaluate(`document.getElementById('toast').textContent`), '语音已导入', 'Late upload replies cannot claim success after device disconnect');
  await evaluate(`window.__uploadError='';document.getElementById('connectionMode').value='service';document.getElementById('lanConnect').click()`); await sleep(500);
  assert.equal(await disabled('#uploadAudio'), false, 'Updated extension service shares the same management controls');
  await evaluate(`window.__calls=[];window.__uploadName='service.wav'`); await click('#uploadAudio');
  await evaluate(`window.__uploadName='service-replaced.wav'`); await click('#audioList .audio-manage');
  assert.deepEqual(await evaluate(`window.__calls.filter(r=>r.op==='pickUpload').map(({kind,replace_id})=>({kind,...(replace_id?{replace_id}:{})}))`), [{kind:'audio'},{kind:'audio',replace_id:id}]);
  await click('#audioList .audio-file-play');
  assert.equal(await evaluate(`window.__calls.filter(r=>r.op==='request'&&r.path==='/api/audio/play'&&r.body.id===${JSON.stringify(id)}&&!r.audioLibrary).length`), 1, 'Explicit service mode keeps authenticated audio playback API');
  assert.deepEqual(await evaluate(`window.__errors`), []);
  console.log('PASS: old firmware downgrade, capability gating, concrete target confirmation, picker cancel/failure, tag replacement and restoration, stable file replacement, custom file RPC and sound-only behavior.');
  console.log('Screenshots: '+output);
}

async function phoneVoiceCases() {
  const el = id => `document.getElementById(${JSON.stringify(id)})`;
  const clear = () => evaluate(`window.__rpcCalls=[];window.__calls=[]`);
  const click = async id => { await evaluate(`${el(id)}.click()`); await sleep(100); };
  const until = async (check, message, timeout = 2200) => {
    const end = Date.now() + timeout;
    do { if (await check()) return; await sleep(25); } while (Date.now() < end);
    throw new Error(message + '\n' + JSON.stringify(await evaluate(`({speech:document.getElementById('phoneSpeechStatus').textContent,toast:document.getElementById('toast')?.textContent,voice:window.__voice,policy:window.__policy,calls:window.__calls.slice(-8),rpc:window.__rpcCalls.slice(-12)})`)));
  };
  const commandRpcs = () => evaluate(`window.__rpcCalls.filter(r=>['robot.move','robot.stop','robot.enable','robot.init','robot.relax','robot.mouth','robot.do','robot.sound','system.reboot','robot.shutdown'].includes(r.method)||r.method==='robot.audio'&&r.params.op!=='status'||r.method==='robot.speech'&&Object.hasOwn(r.params,'enabled'))`);
  const moves = () => evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.move'&&(r.params.vx||r.params.vy||r.params.vyaw)).map(r=>r.params)`);
  const zeroes = () => evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.move'&&!r.params.vx&&!r.params.vy&&!r.params.vyaw).length`);
  const key = type => evaluate(`${el('phoneSpeak')}.dispatchEvent(new KeyboardEvent(${JSON.stringify(type)},{key:' ',code:'Space',bubbles:true,cancelable:true}))`);
  const start = async () => {
    const count = await evaluate(`window.__phoneRequests.length`);
    await key('keydown'); await sleep(35);
    assert.equal(await evaluate(`window.__phoneRequests.length`), count + 1, 'Holding starts one native session');
    return evaluate(`window.__phoneLast`);
  };
  const release = async () => { await key('keyup'); await sleep(20); };
  const say = async text => { const request = await start(); await release(); await evaluate(`window.__phoneReply(${JSON.stringify(text)})`); await sleep(180); return request; };
  const velocity = async (vx, vy = 0, vyaw = 0) => {
    await until(async () => { const values = await moves(); return values.length && Math.abs(values.at(-1).vx-vx)<1e-8 && Math.abs(values.at(-1).vy-vy)<1e-8 && Math.abs(values.at(-1).vyaw-vyaw)<1e-8; }, `Expected wire velocity ${vx},${vy},${vyaw}: ${await evaluate(`${el('phoneSpeechStatus')}.textContent`)}`);
  };
  const pad = () => evaluate(`(()=>{document.querySelector('.bottom-nav [data-tab="control"]').click();document.querySelector('.joysticks').scrollIntoView({block:'center'});const b=document.getElementById('movePad').getBoundingClientRect();return{x:b.x+b.width*.5,y:b.y+b.height*.02,id:1};})()`);
  assert.equal(await evaluate(`window.DuckPhoneVoice.commands.length`), 30);
  assert.equal(await evaluate(`document.querySelectorAll('#phoneVoiceCommands tr').length`), 40);
  assert.equal(await evaluate(`${el('quickStandUp')}.compareDocumentPosition(document.querySelector('.joysticks'))&Node.DOCUMENT_POSITION_FOLLOWING`), 4);
  assert.equal(await evaluate(`${el('quickShutdown')}.compareDocumentPosition(document.querySelector('.joysticks'))&Node.DOCUMENT_POSITION_FOLLOWING`), 4);
  await evaluate(`${el('phoneVoiceHelp')}.open=true;${el('phoneVoiceHelp')}.scrollIntoView({block:'start'})`);
  await cdp('Emulation.setDeviceMetricsOverride', {width:320,height:720,deviceScaleFactor:1,mobile:true});
  assert.equal(await evaluate(`document.documentElement.scrollWidth`), 320, 'Bilingual table fits small screen');
  await screenshot('0.1.11-bilingual-help-320');
  await cdp('Emulation.setDeviceMetricsOverride', {width:390,height:844,deviceScaleFactor:1,mobile:true});
  await evaluate(`${el('phoneVoiceHelp')}.open=false;window.__autoPosture=true`);
  await click('voiceToggle'); assert.equal(await evaluate(`window.__voice`), false);
  await clear(); await click('quickShutdown');
  assert.equal(await evaluate(`${el('powerDialog')}.open`), true);
  assert.equal((await commandRpcs()).some(r=>r.method==='robot.shutdown'), false);
  await click('cancelPower');

  await clear(); await click('phoneSpeak');
  assert.equal(await evaluate(`window.__phoneRequests.length`), 0, 'A click without hold is not a recording');
  const submissions = () => evaluate(`window.__rpcCalls.filter(r=>r.method==='voice.chat'&&r.params.op==='submit').map(r=>r.params.text)`);
  await clear(); await say('讲个笑话');
  assert.deepEqual(await submissions(), [], 'Disabled XiaoZhi never auto-starts');
  assert.match(await evaluate(`${el('phoneSpeechStatus')}.textContent`), /小智已关闭/);
  await click('chatToggle');
  await until(()=>evaluate(`!${el('chatSend')}.disabled`),'Shared control can now chat');
  await click('chatToVoice');
  await clear(); const spoken = await say('你会坐下吗？');
  await evaluate(`window.__phoneReply('你会坐下吗？',${JSON.stringify(spoken)})`); await sleep(40);
  assert.deepEqual(await submissions(), ['你会坐下吗？'], 'One final speech result submits once');
  assert.equal((await commandRpcs()).length,0,'Mentioning a command cannot actuate');
  await clear(); await say('张嘴');
  assert.equal((await commandRpcs()).filter(r=>r.method==='robot.mouth').length,1,'Controls remain available during chat');
  assert.deepEqual(await submissions(),[]);
  await clear(); await say('前进101步');
  assert.deepEqual(await submissions(),[]);
  assert.equal((await commandRpcs()).length,0);
  await evaluate(`window.__initError={code:-32000,message:'safety protection latched'}`);
  await clear(); await say('初始化');
  assert.equal((await commandRpcs()).filter(r=>r.method==='robot.init').length,1);
  assert.deepEqual(await submissions(),[], 'Rejected action never becomes a chat');
  await evaluate(`window.__initError=null`);
  await clear(); await say('不要坐下');
  assert.equal((await commandRpcs()).length,0);
  assert.deepEqual(await submissions(),['不要坐下']);
  await clear(); const ignored = await start(); await click('phoneCancel');
  await evaluate(`window.__phoneReply('讲个笑话',${JSON.stringify(ignored)})`); await sleep(50);
  assert.deepEqual(await submissions(),[], 'No chat after cancellation');
  await click('chatToggle');

  await clear();
  const early = await start();
  assert.match(await evaluate(`${el('phoneSpeechEngine')}.textContent`), /中文和英文离线模型/);
  await evaluate(`window.__phoneReply('张嘴')`); await sleep(100);
  assert.equal((await commandRpcs()).length, 0, 'A premature final while still held cannot execute');
  await release();
  await clear(); const first = await start();
  assert.match(await evaluate(`${el('phoneSpeechStatus')}.textContent`), /正在听/);
  assert.equal((await commandRpcs()).length, 0, 'Holding only records');
  await release(); await evaluate(`window.__phoneReply('张嘴')`); await sleep(120);
  assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.mouth').map(r=>r.params)`), [{open:1}]);
  await evaluate(`window.__phoneReply('张嘴',${JSON.stringify(first)})`); await sleep(50);
  assert.equal(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.mouth').length`), 1, 'Final result executes once');
  assert.ok(await evaluate(`window.__calls.some(r=>r.op==='phoneSpeechFinish'&&r.session===${JSON.stringify(first.session)})`));

  await clear(); await evaluate(`window.__phoneHoldLoading=true`); const loading = await start();
  assert.match(await evaluate(`${el('phoneSpeechStatus')}.textContent`), /加载内置语音模型/);
  await release(); await sleep(50); await evaluate(`window.__phoneReply('前进',${JSON.stringify(loading)})`); await sleep(50);
  assert.equal((await commandRpcs()).length, 0, 'Releasing while loading cancels and ignores late text');
  await evaluate(`window.__phoneHoldLoading=false`);
  await clear(); const cancelled = await start(); await click('phoneCancel');
  await evaluate(`window.__phoneReply('张嘴',${JSON.stringify(cancelled)})`); await sleep(50);
  assert.equal((await commandRpcs()).length, 0, 'Cancelled recognition cannot act');
  await clear(); const wrong = await start(); await release();
  await evaluate(`window.__phoneReply('张嘴',${JSON.stringify(wrong)},{session:'another-session'})`); await sleep(70);
  assert.equal((await commandRpcs()).length, 0, 'Wrong-session final rejected');
  await evaluate(`window.__phoneError='请授予麦克风权限，授权后重新按住'`); await start(); await sleep(60);
  assert.match(await evaluate(`${el('phoneSpeechStatus')}.textContent`), /权限/); await release(); await evaluate(`window.__phoneError=''`);
  for (const phrase of ['不要前进', "Don't move forward", '前进然后坐下', 'Forward two seconds and sit down', 'Restart Start', '今天天气很好', '确认', 'Confirm', '打开相机', '开启视觉检测', '关闭板载语音', '开启声音联动', '设置页', '低头啄食', '坐站切换', '归零运动', '前进0秒', '前进两步一秒']) {
    await clear(); await say(phrase); assert.equal((await commandRpcs()).length, 0, `Removed/invalid whole utterance must not act: ${phrase}`);
  }
  await evaluate(`${el('phoneLanguage')}.value='en';${el('phoneLanguage')}.dispatchEvent(new Event('change'))`); await sleep(50);
  await clear(); const english = await say('Duck, please close your mouth');
  assert.equal(english.language, 'en');
  assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.mouth').map(r=>r.params)`), [{open:0}]);
  await evaluate(`${el('phoneLanguage')}.value='zh';${el('phoneLanguage')}.dispatchEvent(new Event('change'))`); await sleep(50);

  await clear(); await say('前进'); await velocity(.1); const continuous = (await moves()).length;
  await sleep(1200); assert.ok((await moves()).length > continuous, 'Bare forward continues beyond one second');
  await evaluate(`window.__speechDelay=160`); await clear();
  await until(()=>evaluate(`window.__rpcCalls.some(r=>r.method==='robot.speech'&&Object.keys(r.params).length===0)`),'A previous movement preflight is pending');
  await say('Faster'); await velocity(.2);
  assert.doesNotMatch(await evaluate(`${el('phoneSpeechStatus')}.textContent`), /已取消/, 'Cancelled old movement preflight must not cancel its replacement voice command');
  await evaluate(`window.__speechDelay=0`); await say('前进'); await velocity(.1);
  for (const [phrase, expected] of [['加速',.2],['Faster',.3],['快一点',.4],['Speed up',.4],['前进',.1],['后退',-.1],['后退',-.2],['Backward',-.3],['后退',-.4],['后退',-.4],['Slower',-.3],['减速',-.2],['减速',-.1]]) {
    await clear(); await say(phrase); await velocity(expected);
  }
  await clear(); await say('减速'); await sleep(150); assert.ok(await zeroes()); assert.equal((await moves()).some(v=>v.vx>0), false, 'Reverse deceleration never reverses');
  await clear(); await sleep(160); assert.equal((await moves()).length, 0, 'Reverse deceleration stays at zero after the final result');
  await clear(); await say('减速'); assert.equal((await moves()).length, 0, 'Slower at rest remains stopped');
  await clear(); await say('Faster'); await velocity(.1);
  await clear(); await say('右移'); await velocity(0,-.1,0);
  assert.match(await evaluate(`${el('moveValue')}.textContent`), /VY 0\.10/, 'User right-positive coordinates are shown, wire is left-positive');
  await clear(); await say('加速'); assert.equal((await moves()).some(v=>v.vx!==0), false, 'Cannot accelerate sideways motion');
  assert.match(await evaluate(`${el('phoneSpeechStatus')}.textContent`), /加减速只适用于/);
  await say('停止'); await sleep(100);
  await clear(); await say('Move left'); await velocity(0,.1,0); await say('Stop');
  await evaluate(`${el('linearSpeed')}.value='0.07';${el('turnSpeed')}.value='0.20';${el('saveJoystickSpeed')}.click()`); await sleep(100);
  await clear(); await say('左转'); await velocity(0,0,.2); await sleep(1000); assert.ok(await zeroes(), 'Bare turn ends after one second');
  await clear(); await say('Forward for 0.3 seconds'); await velocity(.1); await sleep(350); assert.ok(await zeroes());
  await clear(); await say('后退两步'); await velocity(-.1); await sleep(650); assert.ok(await zeroes(), 'Two steps use 0.6 seconds then release');
  await clear(); await say('前进半米'); await velocity(1/6); await sleep(3000); assert.ok(await zeroes(), 'Half metre uses configured 1/6 m/s and three seconds');
  await clear(); await say('前进一秒'); await say('后退'); await clear(); await sleep(1100);
  await velocity(-.1); assert.equal(await zeroes(), 0, 'Expired previous timer cannot stop replacement continuous movement');
  await say('停止');
  await evaluate(`${el('voiceDuration')}.value='1';${el('saveVoiceSettings')}.click()`); await sleep(100);
  await clear(); await say('前进两秒'); assert.equal((await moves()).length, 0, 'Configured duration limit rejects oversize task');
  await evaluate(`${el('voiceDuration')}.value='30';${el('saveVoiceSettings')}.click()`); await sleep(100);

  await clear(); const held = await start(); const point = await pad();
  await cdp('Input.dispatchTouchEvent', {type:'touchStart',touchPoints:[point]}); await sleep(150);
  await evaluate(`window.__phoneReply('右转',${JSON.stringify(held)})`); await sleep(120);
  await cdp('Input.dispatchTouchEvent', {type:'touchEnd',touchPoints:[]}); await sleep(100);
  assert.ok((await moves()).some(v=>v.vx>0)); assert.equal((await moves()).some(v=>v.vyaw!==0), false, 'Joystick cancels pending recognition');
  await clear(); await say('左转'); const takeover = await pad();
  await cdp('Input.dispatchTouchEvent', {type:'touchStart',touchPoints:[takeover]}); await sleep(150);
  await clear(); await sleep(200); assert.ok((await moves()).some(v=>v.vx>0)); assert.equal((await moves()).some(v=>v.vyaw!==0), false);
  await cdp('Input.dispatchTouchEvent', {type:'touchEnd',touchPoints:[]}); await sleep(1050);
  assert.equal((await moves()).some(v=>v.vyaw!==0), false, 'Joystick release never restores prior voice movement');
  await clear(); await say('后退'); await evaluate(`window.duckNativeEvent({type:'pause'})`); await sleep(120);
  const backgroundCount=(await moves()).length; await sleep(350); assert.equal((await moves()).length,backgroundCount); assert.ok(await zeroes());
  await evaluate(`window.duckNativeEvent({type:'resume'})`);
  for (const event of ['pause','networkLost']) {
    await clear(); const stale = await start(); await release();
    await evaluate(`window.duckNativeEvent({type:${JSON.stringify(event)},reason:'fake connection change'})`); await sleep(80);
    await evaluate(`window.__phoneReply('张嘴',${JSON.stringify(stale)})`); await sleep(80);
    assert.equal((await commandRpcs()).some(r=>r.method==='robot.mouth'), false);
    if(event==='pause')await evaluate(`window.duckNativeEvent({type:'resume'})`);
    else{await click('lanConnect');await sleep(350);assert.equal(await evaluate(`${el('connectionLabel')}.textContent`),'已连接');}
  }
  await clear(); const switched = await start(); await release(); await click('lanConnect'); await sleep(350);
  await evaluate(`window.__phoneReply('张嘴',${JSON.stringify(switched)})`); await sleep(80);
  assert.equal((await commandRpcs()).some(r=>r.method==='robot.mouth'), false, 'Old connection speech discarded');

  await clear(); await say('Init'); assert.equal(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.init').length`),1);
  assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.enable')`),false,'Init is a separate protocol command');
  await evaluate(`window.__initError={code:-32000,message:'safety protection latched'}`); await clear(); await say('初始化');
  assert.match(await evaluate(`${el('phoneSpeechStatus')}.textContent`),/safety protection latched/,'Original init protection error remains visible');
  assert.equal(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.init').length`),1,'Protection rejection is not retried');
  assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.enable')`),false,'Protection rejection does not substitute enable');
  await evaluate(`window.__initError=null`);
  await evaluate(`window.__emitPolicy('stand')`); await clear(); await say('Stand up');
  assert.equal(await evaluate(`window.__rpcCalls.some(r=>['robot.enable','robot.do'].includes(r.method))`),false,'Already standing does not toggle');
  await click('chatToggle');
  await clear(); await say('坐下'); await until(()=>evaluate(`window.__policy==='sit'`),'Sit reaches seated pose');
  assert.deepEqual(await submissions(), [], 'Sit remains a command when chat is enabled');
  assert.equal(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.do'&&r.params.skill==='sit_toggle').length`),1);
  await clear(); await say('sitdown'); assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.do')`),false,'Already seated stays seated');
  assert.deepEqual(await submissions(), [], 'A no-op posture does not fall through to chat');
  await click('chatToggle');
  await clear(); await say('起来'); await until(()=>evaluate(`window.__policy==='stand'`),'Stand from seated pose');
  assert.equal(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.do'&&r.params.skill==='sit_toggle').length`),1);
  await clear(); await say('捡东西');
  assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.do').map(r=>r.params)`),[{skill:'ground_pick'}]);
  await clear(); await say('Relax'); assert.ok(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.relax')`));
  await evaluate(`window.__audioSupported=true;${el('refreshSystem')}.click()`); await sleep(120);
  await evaluate(`${el('audioMouth')}.checked=true`); await clear(); await say('Hello');
  assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.audio'&&r.params.op==='play').map(r=>r.params)`),[{op:'play',tag:'greet',mouth:true}]);
  assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.mouth')`),false,'Board controls the beak during audio playback');
  await clear(); await say('Stop sound'); assert.ok(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.audio'&&r.params.op==='stop')`));
  assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.stop')`),false,'Quiet affects sound only');
  for(const phrase of ['关机','Restart']){
    await clear();await say(phrase);assert.equal(await evaluate(`${el('powerDialog')}.open`),true);
    assert.equal((await commandRpcs()).some(r=>['robot.shutdown','system.reboot'].includes(r.method)),false,'Voice power requires touch');
    await click('cancelPower');
  }

  await evaluate(`window.__serviceHandshake=true;${el('connectionMode')}.value='service';${el('lanConnect')}.click()`);await sleep(500);
  assert.equal(await evaluate(`${el('connectionLabel')}.textContent`),'已连接');
  await clear();await say('关闭板载语音');assert.equal(await evaluate(`window.__voice`),true,'Removed board-voice alias cannot turn voice off');
  await click('voiceToggle'); assert.equal(await evaluate(`window.__voice`),false);
  await clear();await say('张嘴');assert.ok(await evaluate(`window.__calls.some(r=>r.op==='controlEnvelope'&&r.body.kind==='mouth'&&r.body.open===1)`));
  await clear();await say('前进');await sleep(1100);
  let serviceMoves=await evaluate(`window.__calls.filter(r=>r.op==='controlEnvelope'&&r.body.kind==='manual').map(r=>r.body)`);
  assert.ok(serviceMoves.length>2);assert.ok(serviceMoves.every(v=>v.vx===.1&&v.vy===0&&v.vyaw===0));
  await say('加速');await say('加速');await clear();await say('加速');
  serviceMoves=await evaluate(`window.__calls.filter(r=>r.op==='controlEnvelope'&&r.body.kind==='manual').map(r=>r.body)`);
  assert.ok(serviceMoves.length);assert.equal(serviceMoves.at(-1).vx,.3,'Extension service cap remains 0.3');
  assert.match(await evaluate(`${el('phoneSpeechStatus')}.textContent`),/速度上限/);
  await say('停止');await sleep(150);
  await evaluate(`document.querySelector('.bottom-nav [data-tab="control"]').click();${el('phoneSpeak')}.scrollIntoView({block:'center'})`);
  await screenshot('0.1.11-phone-voice-control');
  assert.deepEqual(await evaluate(`window.__errors`),[]);
  console.log('PASS: bilingual hold/release, command templates, movement limits, cancellation, init, target posture, linked audio and touch-confirmed power on web and service.');
  console.log('Screenshots: '+output);
}

async function reconnectCases() {
  const text = id => evaluate(`document.getElementById('${id}').textContent`);
  const connected = `document.getElementById('connectionLabel').textContent==='已连接'`;
  const drop = `window.__cameraChannel.readyState='closed';window.__cameraChannel.onclose()`;
  async function connect(mode = 'web') {
    await evaluate(`window.__loginHold=false;window.__serviceHandshake=true;document.getElementById('connectionMode').value='${mode}';document.getElementById('lanConnect').click();if(document.getElementById('deviceDialog').open)document.getElementById('closeDevices').click()`);
    await waitFor(connected, 'Manual connection must remain available');
    await waitFor(`window.__cameraChannel.readyState==='open'`, 'Control channel must open');
    await sleep(100);
    await evaluate(`window.__calls=[];window.__rpcCalls=[];window.__loginTimes=[]`);
  }
  await evaluate(`window.__voice=false;document.getElementById('refreshSystem').click()`); await sleep(120);
  for (const ip4 of ['', '192.168.1.99']) {
    await evaluate(`window.__netStatus={state:'connected',ssid:'Duck Home',ip4:${JSON.stringify(ip4)}};document.getElementById('refreshSystem').click()`); await sleep(120);
    assert.equal(await text('connectionLabel'), '已连接');
    assert.equal(await evaluate(`document.getElementById('hostInput').value`), '192.168.1.2', 'A network report cannot retarget the active session');
  }
  await evaluate(`window.__netStatus=null;window.__rpcCalls=[];window.__calls=[];document.getElementById('phoneSpeak').dispatchEvent(new KeyboardEvent('keydown',{key:' ',bubbles:true,cancelable:true}))`); await sleep(50);
  const oldSpeech = await evaluate(`window.__phoneLast`);
  await evaluate(`window.__cameraChannel.readyState='closed';window.__cameraChannel.onclose()`); await sleep(150);
  assert.notEqual(await text('connectionLabel'), '已连接');
  await evaluate(`window.__phoneReply('关机',${JSON.stringify(oldSpeech)})`);
  await waitFor(connected, 'A dropped web control channel must reconnect automatically');
  assert.equal(await text('connectionLabel'), '已连接', 'A dropped web control channel must reconnect automatically');
  assert.equal(await evaluate(`window.__calls.filter(r=>r.op==='login').length`), 1);
  assert.equal(await evaluate(`document.getElementById('powerDialog').open`), false);
  assert.equal(await evaluate(`window.__rpcCalls.some(r=>['robot.enable','robot.mouth','robot.do','robot.shutdown','system.reboot'].includes(r.method)||r.method==='robot.move'&&(r.params.vx||r.params.vy||r.params.vyaw))`), false, 'Reconnection must not replay any previous motion or speech command');
  for (const mode of ['web', 'service']) {
    await connect(mode);
    await evaluate(`window.__reconnectStart=performance.now();window.duckNativeEvent({type:'networkLost',reason:'模拟 Wi-Fi 中断'})`);
    assert.notEqual(await text('connectionLabel'), '已连接');
    await waitFor(connected, `${mode}: a network loss must reconnect automatically`);
    assert.deepEqual(await evaluate(`window.__calls.filter(r=>r.op==='login').map(r=>({host:r.host,mode:r.mode}))`), [{host:'192.168.1.2',mode}]);
    assert.ok(await evaluate(`window.__loginTimes[0]-window.__reconnectStart>=1900`));
    assert.equal(await evaluate(`window.__calls.some(r=>['scan','connect'].includes(r.op))`), false, 'Reconnect uses the selected duck directly');
  }
  for (const id of ['openDevices', 'scanDevices']) {
    await connect();
    await evaluate(`${drop};document.getElementById('${id}').click()`); await sleep(2250);
    assert.equal(await evaluate(`window.__calls.some(r=>r.op==='login')`), false, `${id}: manual interaction cancels a scheduled retry`);
    assert.notEqual(await text('connectionLabel'), '已连接');
    await connect();
    await evaluate(`window.__loginHold=true;${drop}`);
    await waitFor(`window.__calls.some(r=>r.op==='login')`, `${id}: the retry should be in flight`);
    assert.equal(await evaluate(`document.getElementById('${id}').disabled`), false, 'Manual cancellation must remain accessible during an automatic attempt');
    await evaluate(`document.getElementById('${id}').click();window.__loginHold=false;window.__finishLogin()`); await sleep(2250);
    assert.notEqual(await text('connectionLabel'), '已连接', `${id}: a cancelled login reply cannot reconnect the page`);
    assert.equal(await evaluate(`window.__calls.filter(r=>r.op==='login').length`), 1, `${id}: a cancelled attempt cannot schedule another retry`);
  }
  await connect();
  await evaluate(drop); await sleep(100);
  await evaluate(`document.getElementById('disconnectDevice').click()`); await sleep(2250);
  assert.equal(await evaluate(`window.__calls.some(r=>r.op==='login')`), false, 'An explicit disconnect cancels scheduled reconnection');
  assert.notEqual(await text('connectionLabel'), '已连接');
  assert.deepEqual(await evaluate(`window.__errors`), []);
  await connect();
  console.log('PASS: web/service reconnect after two seconds without BLE discovery or replay; connection/scan/disconnect cancel pending retries and late login replies.');
}

(async () => {
  try {
    const portFile = path.join(profile, 'DevToolsActivePort');
    for (let i = 0; i < 100 && !fs.existsSync(portFile); i++) await sleep(100);
    const port = fs.readFileSync(portFile, 'utf8').split(/\r?\n/)[0];
    const targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
    socket = new WebSocket(targets.find(target => target.type === 'page').webSocketDebuggerUrl);
    await new Promise((resolve, reject) => { socket.onopen = resolve; socket.onerror = reject; });
    socket.onmessage = event => {
      const message = JSON.parse(event.data); const entry = waiting.get(message.id);
      if (!entry) return; waiting.delete(message.id); clearTimeout(entry.timer);
      if (message.error) entry.reject(new Error(JSON.stringify(message.error))); else entry.resolve(message.result);
    };
    await cdp('Page.enable'); await cdp('Runtime.enable');
    await cdp('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 1, mobile: true });
    await cdp('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 2 });
    await cdp('Page.addScriptToEvaluateOnNewDocument', { source: mock });
    await cdp('Page.navigate', { url: pathToFileURL(path.resolve(__dirname, '../index.html')).href });
    await sleep(500);
    const errors = await evaluate(`window.__errors||[]`);
    assert.deepEqual(errors, []);
    assert.equal(await evaluate(`document.querySelector('.device-button strong').textContent`), '橙子鸭');
    assert.equal(await evaluate(`document.querySelectorAll('.device-button').length`), 2);
    assert.equal(await evaluate(`document.getElementById('devicePin')`), null, 'BLE must not have a PIN input');
    assert.equal(await evaluate(`document.getElementById('lanAdvanced').open`), false, 'Optional service PIN must be collapsed by default');
    for(const id of ['linearSpeed','turnSpeed','saveJoystickSpeed'])assert.equal(await evaluate(`document.getElementById('${id}').disabled`),true,'Speed settings require a connected duck');
    await evaluate(`document.querySelector('.bottom-nav [data-tab="features"]').click()`);
    const defaultFrame=await evaluate(`(()=>{const frame=document.getElementById('cameraFrame');return{transform:getComputedStyle(frame).transform,video:document.getElementById('cameraVideo').parentElement.id,boxes:document.getElementById('detectionBoxes').parentElement.id,placeholder:document.getElementById('cameraPlaceholder').parentElement.id};})()`);
    assert.equal(defaultFrame.video,'cameraFrame');assert.equal(defaultFrame.boxes,'cameraFrame');assert.equal(defaultFrame.placeholder,'videoBox');
    assert.match(defaultFrame.transform,/matrix\(-1,\s*0,\s*0,\s*-1,/,'Default camera transform: '+JSON.stringify(defaultFrame));
    await evaluate(`document.querySelector('.bottom-nav [data-tab="control"]').click()`);
    await screenshot('01-scan');
    await evaluate(`document.querySelector('.device-button').click()`);
    await sleep(500);
    assert.equal(await evaluate(`document.getElementById('connectionLabel').textContent`), '已连接');
    assert.equal(await evaluate(`document.getElementById('voiceToggle').checked`), true);
    if (process.env.DUCK_TEST_RUST_SE9_ONLY === '1') { await rustSe9Cases(); return; }
    if (process.env.DUCK_TEST_BLE_LIST_ONLY === '1') {
      const rows = "[...document.querySelectorAll('.device-button')].map(b=>[b.querySelector('small').textContent,b.disabled])";
      await evaluate("window.__silentDuck='A';document.getElementById('openDevices').click();document.getElementById('scanDevices').click()");
      await waitFor("!document.getElementById('scanDevices').disabled", 'BLE rescan failed');
      assert.deepEqual(await evaluate(rows), [['A', true], ['B', false]]);
      assert.equal(await evaluate("document.querySelector('.selected .rssi').textContent"), '蓝牙已连接');
      await evaluate("document.querySelector('.device-button:not(.selected)').click()");
      await waitFor("!document.getElementById('deviceDialog').open && document.getElementById('connectionLabel').textContent==='已连接'", 'Switch failed');
      await evaluate("window.__silentDuck='B';document.getElementById('openDevices').click()");
      await waitFor("!document.getElementById('scanDevices').disabled", 'Missing rescan after switching');
      assert.deepEqual(await evaluate(rows), [['B', true], ['A', false]]);
      await evaluate("window.duckNativeEvent({type:'disconnected',transport:'ble'})");
      assert.deepEqual(await evaluate(rows), [['A', false]]);
      assert.deepEqual(await evaluate("window.__errors"), []);
      console.log('BLE list switch, rescan and disconnect passed');
      return;
    }
    if (process.env.DUCK_TEST_JOYSTICK_ONLY === '1') { await joystickCases(); return; }
    if (process.env.DUCK_TEST_ESP32_ONLY === '1') { await esp32Cases(); return; }
    if (process.env.DUCK_TEST_TIMED_MOTIONS_ONLY === '1') { await timedMotionCases(); return; }
    if (process.env.DUCK_TEST_ROLLER_ONLY === '1') { await rollerCases(); return; }
    if (process.env.DUCK_TEST_MODELS_ONLY === '1') { await modelLibraryCases(); return; }
    if (process.env.DUCK_TEST_AUDIO_ONLY === '1') { await audioLibraryCases(); return; }
    if (process.env.DUCK_TEST_PHONE_ONLY === '1') { await phoneVoiceCases(); return; }
    if (process.env.DUCK_TEST_RECONNECT_ONLY === '1') { await reconnectCases(); return; }
    if (process.env.DUCK_TEST_RESTART_ONLY === '1') { await robotRestartCases(); return; }
    if (process.env.DUCK_TEST_SERVO_CALIBRATION_ONLY === '1') { await servoCalibrationCases(); return; }
    if (process.env.DUCK_TEST_OTA_ONLY === '1') {
      await evaluate(`window.__hardwareRevision=undefined;window.__calls=[];window.__rpcCalls=[];
        window.duckNativeEvent({type:'disconnected',transport:'ble'});
        document.querySelector('.bottom-nav [data-tab="settings"]').click()`);
      assert.equal(await evaluate(`document.getElementById('checkUpdate').disabled`), false, 'A live Wi-Fi connection can check updates without BLE');
      assert.equal(await evaluate(`document.getElementById('updateHardware').textContent`), 'V1');
      assert.doesNotMatch(await evaluate(`document.getElementById('updateCard').textContent`), /分开发布|未识别/);
      await evaluate(`document.getElementById('checkUpdate').click()`);
      await waitFor(`document.getElementById('updateCandidate').textContent==='0.10.0'`, 'Old firmware check must finish');
      assert.equal(await evaluate(`document.getElementById('updateHardware').textContent`), 'V1');
      assert.equal(await evaluate(`document.getElementById('updateInstalled').textContent`), '0.9.0');
      assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method.startsWith('update.')).map(r=>[r.method,r.params])`), [
        ['update.status', {}], ['update.check', {component:'daemon'}],
      ]);
      assert.equal(await evaluate(`window.__calls.some(r=>r.op==='bleRpc')`), false);
      assert.equal(await evaluate(`document.getElementById('installUpdate').textContent`), '连接蓝牙安装');
      await evaluate(`document.getElementById('installUpdate').click()`);
      assert.equal(await evaluate(`document.getElementById('deviceDialog').open`), true);
      await waitFor(`!!document.querySelector('.device-button')`, 'Update must offer a BLE device scan');
      await evaluate(`document.querySelector('.device-button').click()`);
      await waitFor(`window.__calls.some(r=>r.op==='bleRpc'&&r.method==='update.check')&&document.getElementById('connectionLabel').textContent==='已连接'&&!document.getElementById('checkUpdate').disabled`, 'Selected duck must check its version over BLE');
      assert.equal(await evaluate(`document.getElementById('updateDialog').open`), false);
      assert.equal(await evaluate(`window.__calls.some(r=>r.method==='update.apply')`), false, 'BLE selection only authorizes the read');
      await evaluate(`window.__hardwareRevision=1;window.__v2Incompatible=true;document.getElementById('checkUpdate').click()`);
      await waitFor(`document.getElementById('updateState').textContent.includes('/dev/ttyS5')`, 'V1 rejection must be visible');
      assert.equal(await evaluate(`document.getElementById('updateHardware').textContent`), 'V1');
      assert.equal(await evaluate(`document.getElementById('installUpdate').disabled`), true);
      assert.equal(await evaluate(`window.__calls.some(r=>r.method==='update.apply')`), false);
      assert.equal(await evaluate(`document.getElementById('connectionLabel').textContent`), '已连接', 'Rejected update preserves the current control connection');
      await evaluate(`document.getElementById('updateCard').scrollIntoView({block:'end'})`); await screenshot('0.1.18-v1-blocked');
      await evaluate(`window.__hardwareRevision=2;window.__v2Incompatible=false`);
      await evaluate(`document.querySelector('.bottom-nav [data-tab="settings"]').click();document.getElementById('checkUpdate').click()`); await sleep(100);
      assert.equal(await evaluate(`document.querySelector('#page-settings > article:last-of-type').id`),'updateCard');
      assert.equal(await evaluate(`document.getElementById('updateInstalled').textContent`),'0.9.0');
      assert.equal(await evaluate(`document.getElementById('updateHardware').textContent`), 'V2');
      assert.equal(await evaluate(`document.getElementById('updateCandidate').textContent`),'0.10.0');
      assert.match(await evaluate(`document.getElementById('updateSource').textContent`),/gitee.com\/offerexe\/microduck_rust\/releases/);
      assert.equal(await evaluate(`document.querySelectorAll('#updateNotes img').length`),0,'Release notes must remain plain text');
      await evaluate(`document.getElementById('updateCard').scrollIntoView({block:'end'})`); await screenshot('0.1.6-update-available');
      await evaluate(`document.getElementById('installUpdate').click()`);
      assert.equal(await evaluate(`document.getElementById('updateDialog').open`),true);
      assert.equal(await evaluate(`window.__calls.filter(r=>r.method==='update.apply').length`),0);
      await screenshot('0.1.6-update-confirmation');
      await evaluate(`document.getElementById('cancelUpdate').click()`);
      assert.equal(await evaluate(`window.__calls.filter(r=>r.method==='update.apply').length`),0);
      await evaluate(`document.getElementById('installUpdate').click();document.getElementById('confirmUpdate').click()`); await sleep(80);
      assert.match(await evaluate(`document.getElementById('updateState').textContent`),/请先关闭板载语音/);
      assert.equal(await evaluate(`window.__calls.filter(r=>r.method==='update.apply').length`),0);
      await evaluate(`document.getElementById('voiceToggle').click()`); await sleep(120);
      await evaluate(`document.getElementById('checkUpdate').click()`); await sleep(100);
      await evaluate(`document.getElementById('installUpdate').click();document.getElementById('confirmUpdate').click();document.getElementById('confirmUpdate').click()`); await sleep(1200);
      assert.equal(await evaluate(`window.__calls.filter(r=>r.method==='update.apply').length`),1);
      assert.deepEqual(await evaluate(`window.__calls.find(r=>r.method==='update.apply').params`),{component:'daemon',target:{exact:'0.10.0'},options:{}});
      assert.match(await evaluate(`document.getElementById('updateState').textContent`),/42%/);
      assert.equal(await evaluate(`document.getElementById('checkUpdate').disabled`),true);
      assert.equal(await evaluate(`document.getElementById('rebootDuck').disabled`),true);
      await screenshot('0.1.6-update-progress');
      await evaluate(`window.__updated=true;window.duckNativeResult({id:window.__applyReply,result:{outcome:'applied',from:'0.9.0',to:'0.10.0'}})`); await sleep(80);
      assert.match(await evaluate(`document.getElementById('updateState').textContent`),/升级完成/);
      assert.equal(await evaluate(`document.getElementById('updateInstalled').textContent`),'0.10.0');
      await evaluate(`document.getElementById('checkUpdate').click()`); await sleep(100);
      assert.match(await evaluate(`document.getElementById('updateState').textContent`),/最新版本/);
      assert.deepEqual(await evaluate(`window.__errors`),[]);
      console.log('PASS: Wi-Fi OTA lookup, V1 fallback, Bluetooth handoff, blocked incompatible install, confirmation, exact-version apply, progress and recheck.');
      console.log('Screenshots: '+output); return;
    }

    assert.equal(await evaluate(`document.getElementById('linearSpeed').value`),'0.10');
    assert.equal(await evaluate(`document.getElementById('turnSpeed').value`),'0.10');
    assert.deepEqual(await evaluate(`({linear:window.__settingsBySerial['ui-test'].linearSpeed,turn:window.__settingsBySerial['ui-test'].turnSpeed})`),{linear:.1,turn:.1},'An older per-duck configuration must acquire both conservative defaults');
    assert.match(await evaluate(`document.getElementById('servoStatus').textContent`),/不支持|更新/,'Older firmware must explain unsupported servo control without breaking the rest of the app');
    assert.equal(await evaluate(`document.querySelectorAll('#servoGroups .servo-row').length`),15);
    assert.equal(await evaluate(`document.querySelectorAll('#servoGroups input[type="checkbox"]:disabled').length`),15,'Old firmware must not unlock any servo');
    await sleep(550); // The first periodic frame arrives after the servo controller resets on connect.
    assert.notEqual(await evaluate(`document.getElementById('servo-live-20').textContent`),'—','Older firmware may show fresh read-only state angles');
    await evaluate(`window.__pauseRobotTelemetry=true`);await sleep(2050);
    assert.equal(await evaluate(`document.getElementById('servo-live-20').textContent`),'—','Old-firmware fallback positions must disappear when telemetry expires');
    await evaluate(`window.__pauseRobotTelemetry=false`);await sleep(550);
    assert.notEqual(await evaluate(`document.getElementById('servo-live-20').textContent`),'—','Fresh telemetry can restore readings without unlocking a servo');
    await evaluate(`document.getElementById('refreshSystem').click()`);await sleep(80);
    assert.equal(await evaluate(`document.getElementById('miniTemp').textContent`), '45°C', 'Home temperature must use board CPU, not the 38°C motors');
    assert.equal(await evaluate(`document.getElementById('systemCpuTemp').textContent`), '45°C');
    assert.equal(await evaluate(`document.getElementById('systemMotorTemp')`), null, 'Do not keep a duplicate motor temperature metric');
    await evaluate(`delete window.__health.cpu_temp_c;document.getElementById('refreshSystem').click()`); await sleep(100);
    assert.equal(await evaluate(`document.getElementById('miniTemp').textContent`), '—', 'Unknown board temperature must not fall back to the motors');
    await evaluate(`window.__health.cpu_temp_c=45;document.getElementById('refreshSystem').click()`); await sleep(100);
    const connectCalls = await evaluate(`window.__calls.filter(r=>r.op==='connect'||r.op==='login')`);
    assert.equal(connectCalls.length, 2);
    assert.equal(connectCalls[0].address, 'A');
    assert.ok(connectCalls.every(call => !Object.hasOwn(call, 'pin')), 'Normal BLE connect and automatic service login must omit PIN');
    assert.equal(connectCalls[1].mode, 'web', 'Normal connection must use the existing 8080 web entry');
    assert.match(await evaluate(`document.getElementById('connectionModeStatus').textContent`), /8080/);
    assert.ok(await evaluate(`window.__signalCalls.some(r=>r.type==='startSession')`), 'Default web connection must complete the real RTC handshake');
    assert.ok(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.health')`), 'Real DuckWebBackend must fetch health over RTC');
    assert.equal(await evaluate(`window.__calls.some(r=>['request','pickUpload','controlEnvelope'].includes(r.op)&&!(r.op==='request'&&r.method==='GET'&&(r.path==='/api/diagnostics'||r.path==='/api/audio'&&r.audioLibrary===true||r.path==='/api/models'&&r.modelLibrary===true)))`), false, 'Default web connection must never depend on native service/8081 calls');
    assert.equal(await evaluate(`document.getElementById('controlHardwareBadge').textContent`), '未发现已知故障');
    assert.equal(await evaluate(`window.__rpcCalls.some(r=>['robot.move','robot.stop','robot.enable','robot.mouth','robot.head','robot.do'].includes(r.method))`), false, 'Connecting and reading status must not send motion');
    for (const id of ['uploadModel','rollbackModel','uploadAudio','audioMouth','stopAudio','detectionToggle']) {
      assert.equal(await evaluate(`document.getElementById('${id}').disabled`), true, id + ' must be disabled in web mode when unsupported');
    }
    const combined = await evaluate(`(()=>{const card=document.getElementById('postureActions');return{title:card.querySelector('h2').textContent,controls:[...card.querySelectorAll('[data-control]')].map(b=>b.dataset.control),grid:document.getElementById('actionGrid').closest('article').id,pages:document.getElementById('actionPagination').closest('article').id,edit:!!card.querySelector('[data-tab="settings"]'),count:document.querySelectorAll('#actionGrid').length};})()`);
    assert.equal(combined.title,'姿态与动作');assert.deepEqual(combined.controls,['enable','init','relax']);assert.equal(combined.grid,'postureActions');assert.equal(combined.pages,'postureActions');assert.equal(combined.edit,true);assert.equal(combined.count,1);
    assert.equal(await evaluate(`document.querySelectorAll('#actionPagination button').length`),2,'Merged actions must retain pagination');
    await evaluate(`document.querySelector('#actionPagination button:last-child').click()`);
    assert.equal(await evaluate(`document.querySelectorAll('#actionGrid .action-button').length`),1);
    await evaluate(`document.querySelector('#actionPagination button:first-child').click()`);
    assert.equal(await evaluate(`document.querySelectorAll('#actionGrid .action-button').length`),4);
    await evaluate(`document.getElementById('postureActions').scrollIntoView({block:'start'})`);
    await screenshot('03-posture-actions');
    await evaluate(`window.scrollTo(0,0)`);
    for (const tab of ['control', 'features', 'system', 'settings']) {
      await evaluate(`document.querySelector('.bottom-nav [data-tab="${tab}"]').click()`);
      await sleep(30);
      const sizes = await evaluate(`({width:innerWidth,body:document.body.scrollWidth,scroll:document.documentElement.scrollWidth})`);
      assert.equal(sizes.scroll, sizes.width, `Horizontal overflow on ${tab}: ${JSON.stringify(sizes)}`);
      await screenshot(`02-${tab}`);
    }
    await evaluate(`document.querySelector('.bottom-nav [data-tab="features"]').click();document.getElementById('cameraToggle').click();`);
    await sleep(50); // Finish the preview button's media.video query before injecting mount variants.
    for(const rotation of [0,90,180,270,null]){
      const quarter=rotation===90||rotation===270;
      const dimensions={width:quarter?720:1280,height:quarter?1280:720};
      await evaluate(`window.__cameraChannel.onmessage({data:JSON.stringify({method:'media.video',params:{width:1280,height:720${rotation===null?'':',rotate:'+rotation}}})});window.__cameraChannel.onmessage({data:JSON.stringify({method:'media.detections',params:{width:${dimensions.width},height:${dimensions.height},boxes:[{x0:100,y0:80,x1:300,y1:210}],took_ms:12}})});`);
      const geometry=await evaluate(`(()=>{const video=document.getElementById('cameraVideo');const frame=document.getElementById('cameraFrame');const svg=document.getElementById('detectionBoxes');const rect=svg.querySelector('rect');const view=svg.viewBox.baseVal,area=svg.getBoundingClientRect(),r=rect.getBoundingClientRect();const combined=new DOMMatrix(getComputedStyle(frame).transform).multiply(new DOMMatrix(getComputedStyle(video).transform));return{angle:Math.round((Math.atan2(combined.b,combined.a)*180/Math.PI+360)%360),className:video.className,x:r.left,y:r.top,expectedX:area.left+(view.width-300)/view.width*area.width,expectedY:area.top+(view.height-210)/view.height*area.height};})()`);
      assert.equal(geometry.angle,((rotation||0)+180)%360,'Apply exactly one extra half-turn after the board mount rotation');
      assert.equal(geometry.className,rotation?`turn${rotation}`:'','Keep the original board mount adaptation on the video');
      assert.ok(Math.abs(geometry.x-geometry.expectedX)<1.2&&Math.abs(geometry.y-geometry.expectedY)<1.2,'Detection boxes must rotate 180° in the upright coordinate space with the video');
    }
    await evaluate(`(()=>{const canvas=document.createElement('canvas');canvas.width=640;canvas.height=360;const context=canvas.getContext('2d');const colors=['#e64646','#29b56b','#397bec','#e5be3e'];for(let i=0;i<4;i++){let x=(i%2)*320,y=Math.floor(i/2)*180;context.fillStyle=colors[i];context.fillRect(x,y,320,180);context.fillStyle='white';context.font='bold 44px sans-serif';context.fillText(String(i+1),x+35,y+70);}window.__cameraTestStream=canvas.captureStream(5);window.__cameraPeer.ontrack({streams:[window.__cameraTestStream]});document.querySelector('.camera-card').scrollIntoView({block:'start'});})()`);
    await sleep(150);
    await screenshot('03-camera-180');
    await evaluate(`document.getElementById('cameraToggle').click();window.__cameraTestStream.getTracks().forEach(track=>track.stop());window.scrollTo(0,0);`);
    await evaluate(`document.querySelector('.bottom-nav [data-tab="features"]').click();document.getElementById('voiceToggle').click()`);
    await sleep(120);
    assert.equal(await evaluate(`window.__voice`), false, 'Explicitly turn off fake voice before testing web movement');
    await evaluate(`document.querySelector('.bottom-nav [data-tab="control"]').click()`);
    await reconnectCases();
    await robotRestartCases();
    // Stand-up uses its completion gate; initialization is a separate command.
    const postureBusy=()=>evaluate(`document.querySelector('[data-control="enable"]').disabled`);
    const standUpText=()=>evaluate(`document.getElementById('standUpStatus').textContent`);
    const enableCalls=()=>evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.enable')`);
    await evaluate(`window.__rpcCalls=[];window.__health.imu.ready=false;document.querySelector('[data-control="enable"]').click()`);await sleep(100);
    assert.equal((await enableCalls()).length,0,'Missing IMU readiness cannot power the body');
    assert.equal(await postureBusy(),false);assert.match(await standUpText(),/IMU/);
    await evaluate(`window.__health.imu.ready=true;window.__standModel=window.__models.slots.stand;delete window.__models.slots.stand;document.querySelector('[data-control="enable"]').click()`);await sleep(100);
    assert.equal((await enableCalls()).length,0,'Missing stand-up model cannot power the body');
    assert.match(await standUpText(),/模型/);
    await evaluate(`window.__models.slots.stand=window.__standModel;window.__pauseRobotTelemetry=true;window.__rpcCalls=[];document.querySelector('[data-control="enable"]').click();document.querySelector('[data-control="enable"]').click();document.querySelector('[data-control="enable"]').click()`);await sleep(120);
    assert.equal((await enableCalls()).length,1,'Repeated stand-up clicks share the in-flight gate');
    assert.deepEqual((await enableCalls())[0].params,{on:true,toggle:false,stand_up:true,ignore_protection:true});
    assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.init')`),false,'Stand-up never substitutes initialization');
    assert.equal(await postureBusy(),true);assert.match(await standUpText(),/尚未确认完成/);
    await evaluate(`document.querySelector('#actionGrid button').click();document.getElementById('movePad').dispatchEvent(new PointerEvent('pointerdown',{pointerId:88,clientX:150,clientY:250}));document.getElementById('openMouth').click()`);await sleep(60);
    assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.do'||r.method==='robot.mouth'||r.method==='robot.move'&&(r.params.vx||r.params.vy||r.params.vyaw))`),false,'No joystick, action or mouth command can interrupt pending stand-up');
    await evaluate(`window.__emitPolicy('stand')`);assert.equal(await postureBusy(),true,'A stand frame without first observing standup is not completion');
    const standTime=await evaluate(`window.__emitPolicy('held',undefined,18.5)`);
    assert.match(await standUpText(),/起身中，剩余 18\.5 秒/);
    assert.equal(await postureBusy(),true,'An active recovery can temporarily hold while it waits for data');
    await evaluate(`window.__emitPolicy('stand',${standTime})`);assert.equal(await postureBusy(),true,'A repeated robot timestamp cannot complete the operation');
    await sleep(10);await evaluate(`window.__emitPolicy('walk')`);
    assert.equal(await postureBusy(),false);assert.match(await standUpText(),/起身完成/);
    await evaluate(`window.__rpcCalls=[];window.__rpcDelay['robot.enable']=160;document.querySelector('[data-control="enable"]').click()`);await sleep(70);
    await evaluate(`window.__emitPolicy('standup')`);await sleep(10);await evaluate(`window.__emitPolicy('stand')`);
    assert.equal(await postureBusy(),true,'Completion telemetry cannot replace the missing acceptance reply');
    await sleep(150);assert.equal(await postureBusy(),false);assert.match(await standUpText(),/起身完成/);
    // Only an explicit unknown-field rejection may trigger the compatibility request.
    await evaluate(`window.__rpcDelay={};window.__rpcCalls=[];window.__unknownIgnore=true;document.querySelector('[data-control="enable"]').click()`);await sleep(120);
    assert.equal((await enableCalls()).length,2);
    assert.deepEqual((await enableCalls())[1].params,{on:true,toggle:false,stand_up:true});
    await evaluate(`window.__emitPolicy('standup')`);await sleep(10);await evaluate(`window.__emitPolicy('stand')`);
    assert.equal(await postureBusy(),false);assert.match(await standUpText(),/起身完成/);
    await evaluate(`window.__rpcCalls=[];window.__unknownIgnore=false;window.__enableRefused=true;document.querySelector('[data-control="enable"]').click()`);await sleep(100);
    assert.equal((await enableCalls()).length,1);assert.equal(await postureBusy(),false);assert.match(await standUpText(),/保护/);
    // Cancelling during preflight or while the old-firmware error is in flight must prevent a late enable/retry.
    await evaluate(`window.__enableRefused=false;window.__rpcCalls=[];window.__rpcDelay['robot.health']=160;document.querySelector('[data-control="enable"]').click()`);await sleep(30);
    await evaluate(`window.duckNativeEvent({type:'pause'})`);await sleep(220);
    assert.equal((await enableCalls()).length,0);assert.match(await standUpText(),/离开前台/);
    await evaluate(`window.duckNativeEvent({type:'resume'});window.__rpcDelay={};window.__rpcDelay['robot.enable']=160;window.__unknownIgnore=true;window.__rpcCalls=[];document.querySelector('[data-control="enable"]').click()`);await sleep(70);
    assert.equal((await enableCalls()).length,1);
    await evaluate(`document.querySelector('[data-control="relax"]').click()`);await sleep(220);
    assert.equal((await enableCalls()).length,1,'Relax cancels even the narrow compatibility retry');
    assert.ok(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.relax')`));
    assert.match(await standUpText(),/卸力/);
    await evaluate(`window.__rpcDelay={};window.__unknownIgnore=false;window.__rpcCalls=[];document.querySelector('[data-control="enable"]').click()`);await sleep(100);
    await evaluate(`document.getElementById('stopMotion').click()`);await sleep(80);
    await evaluate(`window.__emitPolicy('standup')`);await sleep(10);await evaluate(`window.__emitPolicy('stand')`);
    assert.equal((await enableCalls()).length,1);assert.match(await standUpText(),/停止运动/,'Late telemetry cannot finish a cancelled operation');
    // Accelerate only the UI completion deadline; a missing transition must never be called success or replayed.
    await evaluate(`window.__rpcCalls=[];window.__realTimeout=window.setTimeout;window.setTimeout=(fn,ms,...args)=>window.__realTimeout(fn,ms===14000?100:ms,...args);document.querySelector('[data-control="enable"]').click()`);await sleep(180);
    assert.match(await standUpText(),/未确认起身完成.*不会自动重发/);assert.equal(await postureBusy(),false);assert.equal((await enableCalls()).length,1);
    await evaluate(`window.setTimeout=window.__realTimeout;window.__pauseRobotTelemetry=false;window.__policy='stand';document.getElementById('zeroMotion').click();window.__rpcCalls=[]`);await sleep(100);
    await evaluate(`window.__rpcCalls=[];window.__rpcDelay['robot.health']=160;document.querySelector('[data-control="enable"]').click()`);await sleep(30);
    await evaluate(`window.__rpcDelay={};document.getElementById('lanConnect').click()`);await sleep(450);
    assert.equal((await enableCalls()).length,0,'Switching the connection cancels the old preflight');
    assert.match(await standUpText(),/切换/);assert.equal(await evaluate(`document.getElementById('connectionLabel').textContent`),'已连接');
    const webPad = await evaluate(`(()=>{document.querySelector('.joysticks').scrollIntoView({block:'center'});let b=document.getElementById('movePad').getBoundingClientRect();return{x:b.x+b.width*.5,y:b.y+b.height*.2,id:1}})()`);
    await cdp('Input.dispatchTouchEvent', { type:'touchStart', touchPoints:[webPad] }); await sleep(200);
    await cdp('Input.dispatchTouchEvent', { type:'touchEnd', touchPoints:[] }); await sleep(100);
    assert.ok(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.move'&&r.params.vx>0)`), 'Web joystick must use the existing robot.move RPC');
    assert.equal(await evaluate(`window.__calls.some(r=>['request','pickUpload','controlEnvelope'].includes(r.op)&&!(r.op==='request'&&r.method==='GET'&&(r.path==='/api/diagnostics'||r.path==='/api/audio'&&r.audioLibrary===true||r.path==='/api/models'&&r.modelLibrary===true)))`), false, 'Web controls must still avoid 8081');
    await evaluate(`window.__rpcCalls=[];window.__rpcDelay['robot.move']=160`);
    await cdp('Input.dispatchTouchEvent', {type:'touchStart',touchPoints:[webPad]});await sleep(25);
    await evaluate(`window.__rpcCalls=[];window.duckNativeEvent({type:'pause'});`);
    await sleep(250);
    assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.move').map(r=>r.params)`),[{vx:0,vy:0,vyaw:0}],'Pause must send zero and late acknowledgements must not restart movement');
    assert.equal(await evaluate(`document.getElementById('movePad').getAttribute('aria-valuetext')`),'已回中');
    await cdp('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
    await evaluate(`window.__rpcCalls=[];window.__rpcDelay={};window.duckNativeEvent({type:'resume'});`);
    await cdp('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[webPad]});await sleep(140);
    await cdp('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});await sleep(100);
    assert.ok(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.move'&&r.params.vx>0)`),'Resume must allow a new deliberate joystick gesture');
    // Exercise the real pad -> velocity -> RPC path, including default and saved limits.
    const fullPads=()=>evaluate(`(()=>{document.querySelector('.joysticks').scrollIntoView({block:'center'});return ['movePad','turnPad'].map((id,index)=>{const b=document.getElementById(id).getBoundingClientRect();return{x:b.x+b.width*(index?.98:.5),y:b.y+b.height*(index?.5:.02),id:index+1};});})()`);
    const nonzeroMoves=()=>evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.move'&&(r.params.vx||r.params.vy||r.params.vyaw)).map(r=>r.params)`);
    const speedSaves=()=>evaluate(`window.__calls.filter(r=>r.op==='saveSettings').length`);
    const inputSpeeds=async(linear,turn)=>evaluate(`document.getElementById('linearSpeed').value=${JSON.stringify(linear)};document.getElementById('turnSpeed').value=${JSON.stringify(turn)};`);
    const assertLimits=(moves,linear,turn)=>{
      assert.ok(moves.length,'A deliberate gesture must reach robot.move');
      assert.ok(moves.every(m=>Math.abs(m.vx)<=linear+1e-9&&Math.abs(m.vy)<=linear+1e-9&&Math.abs(m.vyaw)<=turn+1e-9),'Every RPC must stay within configured limits');
      assert.ok(moves.some(m=>Math.abs(m.vx-linear)<1e-9),'Full forward stick reaches the configured linear limit');
      assert.ok(moves.some(m=>Math.abs(m.vyaw+turn)<1e-9),'Full right stick reaches the configured angular limit');
    };
    await evaluate(`window.__rpcCalls=[]`);
    await cdp('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:await fullPads()});await sleep(250);
    await cdp('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});await sleep(90);
    assertLimits(await nonzeroMoves(),.1,.1);
    assert.match(await evaluate(`document.getElementById('speedSummary').textContent`),/0\.10 m\/s.*0\.10 rad\/s/);
    // Save while a pointer is held: the old intent must stop and require a new gesture.
    await evaluate(`window.__rpcCalls=[]`);
    const heldSpeedPad=(await fullPads())[0];
    await cdp('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[heldSpeedPad]});await sleep(160);
    assert.ok((await nonzeroMoves()).length);
    await inputSpeeds('0.07','0.20');
    await evaluate(`document.getElementById('saveJoystickSpeed').click()`);await sleep(80);
    assert.equal(await evaluate(`document.getElementById('movePad').getAttribute('aria-valuetext')`),'已回中');
    assert.match(await evaluate(`document.getElementById('speedSummary').textContent`),/0\.07 m\/s.*0\.20 rad\/s/);
    const movesAfterSave=(await nonzeroMoves()).length;
    await cdp('Input.dispatchTouchEvent',{type:'touchMove',touchPoints:[heldSpeedPad]});await sleep(250);
    assert.equal((await nonzeroMoves()).length,movesAfterSave,'Saving must cancel the held pointer and not continue at either old or new speed');
    assert.ok(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.move'&&!r.params.vx&&!r.params.vy&&!r.params.vyaw)`),'Saving while moving must send zero');
    await cdp('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});await sleep(60);
    await evaluate(`window.__rpcCalls=[]`);
    await cdp('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:await fullPads()});await sleep(250);
    await cdp('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});await sleep(90);
    assertLimits(await nonzeroMoves(),.07,.2);
    assert.deepEqual(await evaluate(`({linear:window.__settingsBySerial['ui-test'].linearSpeed,turn:window.__settingsBySerial['ui-test'].turnSpeed})`),{linear:.07,turn:.2});
    await evaluate(`document.querySelector('.bottom-nav [data-tab="settings"]').click();window.__rpcCalls=[]`);
    const beforeInvalidSaves=await speedSaves();
    for(const [linear,turn] of [['','0.2'],['0.31','0.2'],['0','0.2'],['0.07',''],['0.07','1.51'],['0.07','-0.1']]){
      await inputSpeeds(linear,turn);await evaluate(`document.getElementById('saveJoystickSpeed').click()`);await sleep(30);
      assert.match(await evaluate(`document.getElementById('toast').textContent`),/速度请输入/);
      assert.equal(await speedSaves(),beforeInvalidSaves,'Invalid speed values cannot be persisted');
      assert.equal((await nonzeroMoves()).length,0,'Invalid speed values cannot produce a movement');
      assert.match(await evaluate(`document.getElementById('speedSummary').textContent`),/0\.07 m\/s.*0\.20 rad\/s/,'Rejected values leave the active limits unchanged');
    }
    await inputSpeeds('0.07','0.20');
    await evaluate(`document.getElementById('toast').className='';document.getElementById('joystickSpeedCard').scrollIntoView({block:'start'});`);await sleep(250);
    assert.equal(await evaluate(`document.documentElement.scrollWidth<=innerWidth`),true,'Speed configuration must fit the phone viewport');
    await screenshot('05-speed-settings');
    const releaseScreenshots=path.resolve(__dirname,'../../../../../../dist/screenshots');fs.mkdirSync(releaseScreenshots,{recursive:true});
    fs.copyFileSync(path.join(output,'05-speed-settings.png'),path.join(releaseScreenshots,'0.1.4-speed-settings.png'));
    // Do not let a prior device's speed drive while this device's stored settings are loading.
    await evaluate(`window.__settingsReadDelay=650;document.getElementById('lanAdvanced').open=true;document.getElementById('connectionMode').value='web';document.getElementById('connectionMode').onchange();document.getElementById('lanConnect').click()`);
    let settingsLoading=false;
    for(let attempt=0;attempt<50;attempt++){settingsLoading=await evaluate(`window.__loadingSettings>0`);if(settingsLoading)break;await sleep(20);}
    assert.equal(settingsLoading,true,'The fixture must hold the actual loadSettings response');
    assert.equal(await evaluate(`document.getElementById('saveJoystickSpeed').disabled`),true,'Saving is disabled during login configuration loading');
    await evaluate(`document.querySelector('.bottom-nav [data-tab="control"]').click();window.__rpcCalls=[]`);
    const loadingPad=(await fullPads())[0];
    await cdp('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[loadingPad]});await sleep(200);
    assert.equal((await nonzeroMoves()).length,0,'A joystick push during settings loading must not emit movement');
    await sleep(600);
    assert.equal(await evaluate(`window.__loadingSettings`),0);
    assert.equal(await evaluate(`document.getElementById('saveJoystickSpeed').disabled`),false);
    assert.match(await evaluate(`document.getElementById('speedSummary').textContent`),/0\.07 m\/s.*0\.20 rad\/s/,'Reconnect restores this duck\'s saved speed');
    assert.equal((await nonzeroMoves()).length,0,'Completion of login cannot turn a rejected held gesture into motion');
    await cdp('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
    const reconnectSerial=async serial=>{
      await evaluate(`window.__settingsReadDelay=0;window.__deviceSerial=${JSON.stringify(serial)};document.querySelector('.bottom-nav [data-tab="settings"]').click();document.getElementById('lanAdvanced').open=true;document.getElementById('connectionMode').value='web';document.getElementById('connectionMode').onchange();document.getElementById('lanConnect').click();`);
      await sleep(400);
      assert.equal(await evaluate(`document.getElementById('connectionLabel').textContent`),'已连接');
      assert.equal(await evaluate(`window.__nativeSerial`),serial);
    };
    await reconnectSerial('ui-test-second');
    assert.equal(await evaluate(`document.getElementById('linearSpeed').value`),'0.10');assert.equal(await evaluate(`document.getElementById('turnSpeed').value`),'0.10','Another duck receives conservative defaults, not the previous duck\'s configuration');
    await reconnectSerial('ui-test');
    assert.equal(await evaluate(`document.getElementById('linearSpeed').value`),'0.07');assert.equal(await evaluate(`document.getElementById('turnSpeed').value`),'0.20');
    await evaluate(`document.querySelector('.bottom-nav [data-tab="control"]').click();window.__rpcCalls=[]`);
    // New firmware fixture: only explicit Apply emits a set; begin/heartbeat are write-free leases.
    const servoSetCount=()=>evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.joints'&&r.params.op==='set').length`);
    const servoBeginCount=()=>evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.joints'&&r.params.op==='begin').length`);
    const selectedServos=()=>evaluate(`[...document.querySelectorAll('#servoGroups input[type="checkbox"]:checked')].map(e=>Number(e.id.split('-').at(-1)))`);
    await evaluate(`window.__servoSupported=true;document.getElementById('refreshServos').click()`);await sleep(80);
    assert.equal(await evaluate(`document.querySelectorAll('#servoGroups input[type="checkbox"]:disabled').length`),0);
    const liveServos=await evaluate(`window.__servoIds.map((id,index)=>({id,index,position:window.__servoPositions[index],text:document.getElementById('servo-live-'+id).textContent,min:document.getElementById('servo-range-'+id).min,max:document.getElementById('servo-range-'+id).max,disabled:document.getElementById('servo-number-'+id).disabled}))`);
    assert.deepEqual(liveServos.map(j=>j.id),[20,21,22,23,24,30,31,32,33,34,10,11,12,13,14]);
    for(const joint of liveServos){assert.equal(joint.text,(joint.position*180/Math.PI).toFixed(1)+'°');assert.equal(joint.min,'-180');assert.equal(joint.max,'180');assert.equal(joint.disabled,true);}
    assert.match(await evaluate(`document.getElementById('servo-limit-34').textContent`),/独立嘴部舵机/);
    await evaluate(`window.__servoBlockedReason='ONNX 策略正在控制舵机，请先卸力';document.getElementById('refreshServos').click()`);
    await waitFor(`document.getElementById('servo-check-20').disabled&&document.getElementById('servoStatus').textContent.includes('ONNX')`, 'APP 应显示板端拒绝原因');
    assert.equal(await servoBeginCount(),0);
    await evaluate(`window.__servoBlockedReason=null;window.__servoFresh=false;window.__policy='protection';window.__voice=true;window.__health.torque_off=false;document.getElementById('refreshServos').click();document.getElementById('refreshSystem').click()`);
    await waitFor(`!document.getElementById('servo-check-20').disabled&&document.getElementById('voiceToggle').checked`, '倾倒保护下，板端许可应优先于语音和卸力标志');
    await evaluate(`document.getElementById('servo-check-20').click()`);await sleep(50);
    assert.deepEqual(await selectedServos(),[20]);assert.equal(await servoBeginCount(),1);assert.equal(await servoSetCount(),0,'Checking opens only the lease; no motor target is sent');
    assert.equal(await evaluate(`document.getElementById('servo-number-20').disabled`),false);
    assert.equal(await evaluate(`document.getElementById('servo-number-20').value`),'');
    assert.equal(await evaluate(`document.getElementById('servo-live-20').textContent`),'—');
    assert.equal(await evaluate(`document.querySelector('[data-control="enable"]').disabled`),true,'Posture/actions must be gated while servo controls are unlocked');
    await evaluate(`{const range=document.getElementById('servo-range-20');range.value='8';range.dispatchEvent(new Event('input',{bubbles:true}));}`);
    assert.equal(await evaluate(`document.getElementById('servo-number-20').value`),'8');
    assert.equal(await servoSetCount(),0,'Dragging the slider must not write a servo');
    await evaluate(`{const number=document.getElementById('servo-number-20');number.value='12.5';number.dispatchEvent(new Event('input',{bubbles:true}));}`);
    assert.equal(await evaluate(`document.getElementById('servo-range-20').value`),'12.5');
    await sleep(550);
    assert.ok(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.joints'&&r.params.op==='keepalive')`),'An open lease must be kept alive without setting an angle');
    assert.equal(await servoSetCount(),0);
    await evaluate(`document.getElementById('servo-apply-20').click()`);await sleep(60);
    assert.equal(await servoSetCount(),1);
    const servoSet=await evaluate(`window.__rpcCalls.find(r=>r.method==='robot.joints'&&r.params.op==='set').params`);
    assert.equal(servoSet.id,20);assert.ok(Math.abs(servoSet.radians-12.5*Math.PI/180)<1e-10);assert.ok(servoSet.token&&Number.isInteger(servoSet.seq));
    assert.deepEqual(await selectedServos(),[20],'Missing position feedback must not cancel the submitted target');
    await evaluate(`window.__servoFresh=true;window.__voice=false;window.__policy='held';document.getElementById('refreshSystem').click();document.getElementById('refreshServos').click()`);
    await waitFor(`document.getElementById('servo-live-20').textContent!=='—'`, '恢复回报后显示实测角度');
    assert.equal(await evaluate(`document.getElementById('servo-live-20').textContent`),'-16.0°','Live position must not be replaced by the submitted target');
    await evaluate(`document.getElementById('servo-check-21').click()`);await sleep(50);
    assert.deepEqual(await selectedServos(),[20,21]);assert.equal(await servoBeginCount(),1);assert.equal(await servoSetCount(),1);
    await evaluate(`document.getElementById('servo-check-20').click()`);await sleep(50);
    assert.deepEqual(await selectedServos(),[21]);
    assert.ok(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.joints'&&r.params.op==='release'&&r.params.id===20)`),'Unchecking one row releases only that selected servo');
    assert.equal(await evaluate(`document.getElementById('servo-apply-20').disabled`),true);
    await evaluate(`document.getElementById('servo-apply-20').click()`);await sleep(20);assert.equal(await servoSetCount(),1,'An unselected row cannot apply');
    for(const [value,message] of [['181',/180/],['90',/机械范围/],['',/请输入/]]){
      await evaluate(`{const number=document.getElementById('servo-number-21');number.value=${JSON.stringify(value)};number.dispatchEvent(new Event('input',{bubbles:true}));document.getElementById('servo-apply-21').click();}`);await sleep(30);
      assert.match(await evaluate(`document.getElementById('toast').textContent`),message);assert.equal(await servoSetCount(),1,'Invalid targets must be rejected without an RPC set');
    }
    await evaluate(`window.__servoPositions[0]=.15;document.getElementById('refreshServos').click()`);await sleep(70);
    assert.equal(await evaluate(`document.getElementById('servo-live-20').textContent`),'8.6°','All rows continue to show fresh measured angles, including unselected rows');
    await evaluate(`document.getElementById('exitServos').click()`);await sleep(60);
    await evaluate(`document.getElementById('refreshSystem').click()`);await sleep(70);
    await evaluate(`document.getElementById('servo-check-20').click()`);await sleep(50);
    await evaluate(`{const number=document.getElementById('servo-number-20');number.value='12.5';number.dispatchEvent(new Event('input',{bubbles:true}));document.getElementById('toast').className='';}`);
    assert.deepEqual(await selectedServos(),[20]);assert.equal(await servoSetCount(),1,'Presentation target editing must not send another set');
    assert.equal(await evaluate(`document.getElementById('servo-live-20').textContent`),'8.6°');
    assert.equal(await evaluate(`document.getElementById('servo-number-20').value`),'12.5');
    await sleep(250); // Finish the toast fade before capturing the clean presentation state.
    await evaluate(`document.getElementById('servoCard').scrollIntoView({block:'start'})`);await screenshot('04-servos-left');
    await evaluate(`document.querySelectorAll('#servoGroups .servo-group')[1].scrollIntoView({block:'start'})`);await screenshot('04-servos-head');
    await evaluate(`document.querySelectorAll('#servoGroups .servo-group')[2].scrollIntoView({block:'start'})`);await screenshot('04-servos-right');
    assert.equal(await evaluate(`document.documentElement.scrollWidth<=innerWidth`),true,'The full 15-servo panel must fit the phone viewport');
    await evaluate(`document.getElementById('exitServos').click()`);await sleep(60);
    assert.deepEqual(await selectedServos(),[]);assert.equal(await evaluate(`document.getElementById('exitServos').disabled`),true);
    assert.ok(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.joints'&&r.params.op==='release'&&r.params.id===undefined)`),'Exit must release the entire session');
    await evaluate(`document.getElementById('refreshSystem').click()`);await sleep(70);
    await evaluate(`document.getElementById('servo-check-34').click()`);await sleep(50);
    assert.deepEqual(await selectedServos(),[34]);
    await evaluate(`window.duckNativeEvent({type:'pause'})`);await sleep(50);
    assert.deepEqual(await selectedServos(),[]);assert.equal(await evaluate(`document.getElementById('servo-number-34').disabled`),true);
    await evaluate(`window.duckNativeEvent({type:'resume'});document.getElementById('refreshSystem').click()`);await sleep(70);
    await evaluate(`document.getElementById('servo-check-20').click()`);await sleep(50);
    assert.deepEqual(await selectedServos(),[20]);
    await evaluate(`window.dispatchEvent(new Event('blur'))`);await sleep(50);
    assert.deepEqual(await selectedServos(),[]);assert.equal(await evaluate(`document.getElementById('exitServos').disabled`),true);
    await evaluate(`window.dispatchEvent(new Event('focus'));document.getElementById('refreshSystem').click()`);await sleep(70);
    await evaluate(`document.getElementById('servo-check-20').click()`);await sleep(50);
    await evaluate(`document.querySelector('.bottom-nav [data-tab="features"]').click()`);await sleep(50);
    assert.deepEqual(await selectedServos(),[],'Leaving the control page must clear every servo selection');
    await evaluate(`document.querySelector('.bottom-nav [data-tab="control"]').click();document.getElementById('refreshSystem').click()`);await sleep(70);
    await evaluate(`document.getElementById('servo-check-20').click()`);await sleep(50);
    assert.deepEqual(await selectedServos(),[20]);
    const beginsBeforeDisconnect=await servoBeginCount();
    await evaluate(`window.__cameraChannel.readyState='closed';window.__cameraChannel.onclose()`);await sleep(80);
    assert.deepEqual(await selectedServos(),[]);assert.notEqual(await evaluate(`document.getElementById('connectionLabel').textContent`),'已连接');
    await evaluate(`window.__servoActive=false;window.__servoEnabled={};window.__health.torque_off=true;document.getElementById('retryNetwork').click()`);await sleep(450);
    assert.equal(await evaluate(`document.getElementById('connectionLabel').textContent`),'已连接');
    assert.deepEqual(await selectedServos(),[],'Reconnecting must never restore previous unlocks');assert.equal(await servoBeginCount(),beginsBeforeDisconnect);
    assert.equal(await evaluate(`window.__calls.some(r=>['request','pickUpload','controlEnvelope'].includes(r.op)&&!(r.op==='request'&&r.method==='GET'&&(r.path==='/api/diagnostics'||r.path==='/api/audio'&&r.audioLibrary===true||r.path==='/api/models'&&r.modelLibrary===true)))`),false,'The new servo panel must remain on the existing RTC protocol');
    await evaluate(`document.querySelector('.bottom-nav [data-tab="settings"]').click();document.getElementById('lanAdvanced').open=true;document.getElementById('connectionMode').value='service';document.getElementById('connectionMode').onchange();document.getElementById('lanPin').value='12';document.getElementById('lanConnect').click()`);
    await sleep(50);
    assert.equal(await evaluate(`window.__calls.filter(r=>r.op==='login'&&r.mode==='service').length`), 0, 'An explicit invalid service PIN must be rejected before native login');
    assert.match(await evaluate(`document.getElementById('toast').textContent`), /6 位数字/);
    await evaluate(`document.getElementById('lanPin').value='123456';document.getElementById('lanConnect').click()`);
    await sleep(350);
    assert.equal(await evaluate(`window.__calls.filter(r=>r.op==='login').at(-1).pin`), '123456', 'Explicit custom service PIN remains supported');
    await evaluate(`document.querySelector('.bottom-nav [data-tab="settings"]').click();document.getElementById('lanConnect').click()`);
    await sleep(350);
    assert.equal(await evaluate(`Object.hasOwn(window.__calls.filter(r=>r.op==='login').at(-1),'pin')`), false, 'Blank optional PIN must be omitted in a direct LAN login');
    await evaluate(`document.querySelector('.bottom-nav [data-tab="control"]').click();window.__calls=[]`);
    const pads = await evaluate(`(()=>{document.querySelector('.joysticks').scrollIntoView({block:'center'});return ['movePad','turnPad'].map(id=>{let b=document.getElementById(id).getBoundingClientRect();return {x:b.x+b.width*.5,y:b.y+b.height*.2}});})()`);
    const first = { x: pads[0].x, y: pads[0].y, id: 1 };
    await cdp('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [first] });
    await sleep(250);
    const second = { x: pads[1].x + 20, y: pads[1].y, id: 2 };
    await cdp('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [first, second] });
    await sleep(250);
    assert.ok(await evaluate(`window.__calls.some(r=>r.path==='/api/control'&&r.body.kind==='manual'&&r.body.vx>0&&r.body.vyaw!==0)`), 'Both joysticks should control simultaneously');
    assert.equal(await evaluate(`window.__calls.some(r=>r.path==='/api/voice')`), false, 'Manual input must preserve voice listening');
    await cdp('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await sleep(150);
    assert.equal(await evaluate(`window.__calls.filter(r=>r.path==='/api/control'&&r.body.kind==='release').length`), 1);
    await evaluate(`document.getElementById('stopMotion').click()`); await sleep(150);
    await evaluate(`window.__calls=[]`);
    await cdp('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [first] });
    await sleep(200);
    assert.equal(await evaluate(`window.__calls.some(r=>r.path==='/api/control'&&r.body.kind==='manual')`), false, 'Stop latch must block a new push until return to centre');
    await cdp('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] }); await sleep(100);
    await cdp('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [first] }); await sleep(200);
    assert.ok(await evaluate(`window.__calls.some(r=>r.path==='/api/control'&&r.body.kind==='manual')`));
    await cdp('Input.dispatchTouchEvent', { type: 'touchCancel', touchPoints: [] }); await sleep(150);
    assert.equal(await evaluate(`document.getElementById('movePad').getAttribute('aria-valuetext')`), '已回中');
    await evaluate(`window.__calls=[]`);
    await cdp('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [first] }); await sleep(150);
    await evaluate(`window.__stopLatched=true`); await sleep(200);
    const countAtStop = await evaluate(`window.__calls.filter(r=>r.path==='/api/control'&&r.body.kind==='manual').length`);
    await sleep(200);
    assert.equal(await evaluate(`window.__calls.filter(r=>r.path==='/api/control'&&r.body.kind==='manual').length`), countAtStop, 'A stop while held must stop sending nonzero commands');
    assert.equal(await evaluate(`window.__calls.some(r=>r.path==='/api/control'&&r.body.kind==='release')`), false, 'A held stop must not clear its own latch');
    await cdp('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] }); await sleep(100);
    assert.equal(await evaluate(`window.__calls.filter(r=>r.path==='/api/control'&&r.body.kind==='release').length`), 1);
    const servoStatusBeforeReconnect=await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.joints'&&r.params.op==='status').length`);
    const servoSetsBeforeReconnect=await servoSetCount();
    await evaluate(`window.__serviceHandshake=true;window.__lastSocket.readyState=3;window.__lastSocket.onerror();window.__lastSocket.onclose();`);
    assert.equal(await evaluate(`document.getElementById('connectionLabel').textContent`),'已连接','Service HTTP stays connected when the initial RTC attempt fails');
    assert.equal(await evaluate(`document.querySelectorAll('#servoGroups input[type="checkbox"]:disabled').length`),15,'A failed RTC must leave servo adjustment disabled');
    let serviceServosRecovered=false;
    for(let attempt=0;attempt<45;attempt++){
      serviceServosRecovered=await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.joints'&&r.params.op==='status').length>${servoStatusBeforeReconnect}&&!document.getElementById('servo-check-20').disabled&&document.getElementById('servo-live-20').textContent!=='—'`);
      if(serviceServosRecovered)break;
      await sleep(100);
    }
    assert.equal(serviceServosRecovered,true,'After automatic service-mode RTC reconnection, controlReady must restart servo status reads');
    assert.deepEqual(await selectedServos(),[],'Recovered servo reads must not restore unlocks');
    assert.equal(await servoSetCount(),servoSetsBeforeReconnect,'RTC reconnection must not write any servo target');
    // Extension service uses the same RTC stand-up flow, after clearing its existing manual arbiter.
    await evaluate(`window.__rpcCalls=[];window.__calls=[];window.__voice=true;document.querySelector('[data-control="enable"]').click()`);await sleep(100);
    assert.equal((await enableCalls()).length,0);assert.match(await standUpText(),/关闭.*语音/);
    await evaluate(`window.__voice=false;window.__pauseRobotTelemetry=true;window.__calls=[];window.__rpcCalls=[];document.querySelector('[data-control="enable"]').click()`);await sleep(120);
    assert.equal((await enableCalls()).length,1);assert.equal(await postureBusy(),true);
    assert.deepEqual(await evaluate(`window.__calls.filter(r=>r.op==='controlEnvelope').map(r=>r.body)`),[{kind:'release'}],'Service must clear the existing manual arbiter before stand-up');
    assert.equal(await evaluate(`window.__calls.some(r=>r.path==='/api/control'&&['enable','init'].includes(r.body.kind))`),false,'Service must never fall back to its old init/enable endpoints');
    assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.init')`),false);
    await evaluate(`window.__emitPolicy('standup')`);await sleep(10);await evaluate(`window.__emitPolicy('stand')`);
    assert.equal(await postureBusy(),false);assert.match(await standUpText(),/起身完成/);
    await evaluate(`window.__pauseRobotTelemetry=false`);
    // Explicit mouth buttons use semantic commands; their measurement never follows the requested target.
    await evaluate(`window.__voice=false;document.getElementById('connectionMode').value='web';document.getElementById('lanConnect').click()`);await sleep(450);
    await evaluate(`document.getElementById('postureActions').scrollIntoView({block:'start'});window.__rpcCalls=[];document.getElementById('openMouth').click()`);await sleep(60);
    assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.mouth').map(r=>r.params)`),[{open:1}]);
    await evaluate(`document.getElementById('closeMouth').click()`);await sleep(60);
    assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.mouth').map(r=>r.params)`),[{open:1},{open:0}]);
    assert.equal(await evaluate(`window.__rpcCalls.some(r=>['robot.enable','robot.init','robot.joints'].includes(r.method)&&r.params.op!=='status')`),false,'Mouth buttons never power the body or start servo adjustment');
    await sleep(550);
    assert.match(await evaluate(`document.getElementById('mouthReading').textContent`),/5\.7°/,'Actual angle remains the mock telemetry value after open/close commands');
    await screenshot('0.1.5-mouth-actions');
    await evaluate(`window.__pauseRobotTelemetry=true`);await sleep(3100); // 2500 ms expiry plus the 500 ms UI refresh phase.
    assert.match(await evaluate(`document.getElementById('mouthReading').textContent`),/—/,'Stale actual mouth angle must be hidden');
    await evaluate(`window.__pauseRobotTelemetry=false;window.__audioSupported=true;document.getElementById('refreshSystem').click()`);await sleep(100);
    for(const id of ['audioMouth','stopAudio'])assert.equal(await evaluate(`document.getElementById('${id}').disabled`),false,'New runtime enables '+id+' using read-only capability discovery');
    await evaluate(`document.querySelector('.bottom-nav [data-tab="features"]').click();window.__rpcCalls=[]`);
    assert.ok(await evaluate("document.getElementById('audioMouth').checked"));
    assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.audio'&&r.params.op==='play')`),false,'Selecting mouth sync does not start any sound or movement');
    // A chat interaction must reuse the active signalling socket and control DataChannel.
    await waitFor(`!document.getElementById('chatToggle').disabled`, 'Chat automatically fetched status via control');
    assert.equal(await evaluate(`document.getElementById('chatStatus').textContent`),'已关闭');
    await evaluate(`window.__chatSocket=window.__lastSocket;window.__chatControl=window.__cameraChannel`);
    await evaluate(`document.getElementById('chatToggle').click()`);
    await waitFor(`!document.getElementById('chatSend').disabled`, 'Chat enabled via control');
    await evaluate(`document.getElementById('chatText').value='你好';document.getElementById('chatSend').click()`);
    await waitFor(`!document.getElementById('chatCancel').hidden`, 'Chat accepted via control');
    await evaluate(`document.getElementById('chatToggle').click()`);
    await waitFor(`document.getElementById('chatStatus').textContent==='已关闭'`, 'Chat disabled via control');
    assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method==='voice.chat').map(r=>r.params.op)`),['enable','submit','disable']);
    assert.equal(await evaluate(`window.__chatSocket===window.__lastSocket&&window.__chatControl===window.__cameraChannel&&window.__chatControl.readyState==='open'`),true);
    assert.equal(await evaluate(`window.__rpcCalls.filter(r=>r.method==='voice.chat').every(r=>!('key' in r.params))`),true);
    await evaluate(`document.querySelector('#builtinAudio [data-tag="greet"] .audio-play').click()`);await sleep(150);
    assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.audio'&&r.params.op==='play').map(r=>r.params)`),[{op:'play',tag:'greet',mouth:true}]);
    assert.match(await evaluate(`document.getElementById('audioPlaying').textContent`),/打招呼.*嘴巴联动/);
    await evaluate(`document.getElementById('audioMouth').closest('article').scrollIntoView({block:'start'})`);await screenshot('0.1.5-audio-mouth');
    await evaluate(`document.getElementById('voiceToggle').click()`);await sleep(100);
    assert.equal(await evaluate(`window.__voice`),false,'Playing audio must block turning recognition back on');
    assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.speech'&&r.params.enabled===true)`),false);
    await evaluate(`document.querySelector('.bottom-nav [data-tab="control"]').click();window.__rpcCalls=[];document.getElementById('closeMouth').click()`);await sleep(100);
    assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.mouth'||r.method==='robot.audio').slice(0,3).map(r=>[r.method,r.params])`),[['robot.audio',{op:'status'}],['robot.audio',{op:'stop'}],['robot.mouth',{open:0}]],'Manual mouth must end linked playback before sending its target');
    assert.match(await evaluate(`document.getElementById('audioPlaying').textContent`),/没有播放/);
    await evaluate(`document.querySelector('.bottom-nav [data-tab="features"]').click();document.getElementById('audioMouth').click();window.__rpcCalls=[];document.querySelector('#builtinAudio button').click()`);await sleep(100);
    await evaluate(`document.getElementById('stopAudio').click()`);await sleep(100);
    assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.mouth')`),false,'Sound-only start and stop never send mouth commands');
    assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.audio'&&r.params.op==='play').map(r=>r.params)`),[{op:'play',tag:'alarm',mouth:false}]);
    await evaluate(`document.getElementById('powerCard').scrollIntoView({block:'end'});window.__rpcCalls=[];document.getElementById('rebootDuck').click()`);
    assert.equal(await evaluate(`document.getElementById('powerDialog').open`),true);
    assert.equal(await evaluate(`window.__rpcCalls.some(r=>['system.reboot','robot.shutdown'].includes(r.method))`),false,'Opening confirmation cannot send a power command');
    await screenshot('0.1.5-reboot-confirmation');
    await evaluate(`document.getElementById('cancelPower').click()`);await sleep(20);
    assert.equal(await evaluate(`window.__rpcCalls.some(r=>['system.reboot','robot.shutdown'].includes(r.method))`),false,'Cancel cannot send a power command');
    await evaluate(`document.getElementById('rebootDuck').click();document.getElementById('confirmPower').click();document.getElementById('confirmPower').click();document.getElementById('openMouth').click()`);await sleep(350);
    assert.equal(await evaluate(`window.__rpcCalls.filter(r=>r.method==='system.reboot').length`),1,'Repeated confirmation never submits reboot twice');
    assert.deepEqual(await evaluate(`window.__rpcCalls.filter(r=>['robot.speech','robot.stop','system.reboot'].includes(r.method)&&Object.keys(r.params).length+Number(r.method!=='robot.speech')>0).map(r=>[r.method,r.params])`),[['robot.speech',{enabled:false}],['robot.stop',{}],['system.reboot',{}]]);
    assert.equal(await evaluate(`window.__rpcCalls.some(r=>r.method==='robot.mouth')`),false,'Power pending blocks subsequent mouth commands');
    assert.notEqual(await evaluate(`document.getElementById('connectionLabel').textContent`),'已连接');
    assert.match(await evaluate(`document.getElementById('powerStatus').textContent`),/已接受重启请求/);
    await screenshot('0.1.5-power-status');
    await evaluate(`document.getElementById('lanConnect').click()`);await sleep(450);
    await evaluate(`window.__rpcCalls=[];window.__powerFailure=true;document.getElementById('shutdownDuck').click();document.getElementById('confirmPower').click()`);await sleep(350);
    assert.equal(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.shutdown').length`),1);
    assert.match(await evaluate(`document.getElementById('powerStatus').textContent`),/未确认.*不会自动重试/);
    assert.notEqual(await evaluate(`document.getElementById('connectionLabel').textContent`),'已连接');
    await sleep(300);
    assert.equal(await evaluate(`window.__rpcCalls.filter(r=>r.method==='robot.shutdown').length`),1,'Lost power result must not be automatically replayed');
    await evaluate(`window.__powerFailure=false;document.getElementById('connectionMode').value='service';document.getElementById('lanConnect').click()`);await sleep(400);
    await evaluate(`window.__calls=[];document.getElementById('shutdownDuck').click();document.getElementById('confirmPower').click()`);await sleep(350);
    assert.deepEqual(await evaluate(`window.__calls.filter(r=>r.path==='/api/system/power').map(r=>r.body)`),[{action:'shutdown'}],'Extension mode uses its authenticated API exactly once');
    assert.match(await evaluate(`document.getElementById('powerStatus').textContent`),/已接受关机请求/);
    assert.deepEqual(await evaluate(`window.__errors`), []);
    console.log('PASS: web/service shared stand-up flow, telemetry confirmation, guarded controls, cancellation and narrow compatibility retry; joystick limits and persistence; old firmware and 15-servo controls; service RTC reconnect; camera +180° alignment and merged actions; audio/power regressions.');
    console.log('Screenshots: ' + output);
  } finally {
    if (socket) { try { await cdp('Browser.close'); } catch {} socket.close(); }
    child.kill();
    // The browser may still have files open; temp profiles are left to OS cleanup.
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
