(function () {
  'use strict';
  const $ = id => document.getElementById(id);
  const C = window.DuckCore;
  const state = {
    online: false, ble: false, connecting: false, scanning: false, scanAt: 0, devices: [], mode: 'web', signallingPort: 8443, foreground: true,
    settings: C.settings(), host: '', name: '', serial: '', bleSerial: '', bleAddress: '', bleSe9: false, network: {},
    phoneNetwork: null, phoneReason: '', duckNetworkAt: 0, networkSource: '', networkEpoch: 0, networkError: null,
    connectionPhase: '', discoveryWarning: '', connectionRoute: null, loginEpoch: null,
    networkBinding: null, connectionPin: '',
    wifiBusy: false, wifiTarget: '', wifiMessage: '', wifiMessageError: false, wifiSsidEdited: false,
    status: null, models: { items: [], slots: {} }, audio: { items: [], tags: [] }, webSoundPlayed: false,
    preferAudioMouth: true,
    actionPage: 0, camera: false, cameraRotation: 0, stopLatched: false, driveModeTask: null, modelTask: null,
    requireCenter: false, rearmPending: false, lastStatusAt: 0, statusPending: false,
    powerBusy: false, powerMessage: '', mouthAt: 0, mouthTime: null, mouthAngle: null
  };
  const pending = new Map();
  let nextId = 1;
  let toastTimer;
  let sessionEpoch = 0;
  let controlEpoch = 0;
  let webBackend = null;
  let updater = null;
  let updateIntent = null;
  let checkAfterBle = false;
  let phoneReadEpoch = 0;
  let standUpTask = null;
  let standUpRobotTime = null;
  let phoneSpeechTask = null, phoneMotion = null, phoneCommandTask = null, phoneGeneration = 0;
  let webReconnect = null;
  let audioUploadTask = null;
  const diagnostics = new window.DuckDiagnostics.Monitor(
    () => native('request', { method: 'GET', path: '/api/diagnostics' }, 12000),
    view => window.DuckDiagnostics.render(document, ['controlHardware', 'systemHardware'], view));
  const chat = window.DuckVoiceChat.mount(document, (method, params) => rtc.rpc(method, params, 4500));
  function closeRtc() { $('modelPin').value = ''; $('modelResult').textContent = ''; state.models = { items: [], slots: {} }; renderModels(); servos.disconnect(); if (webBackend) webBackend.close(); webBackend = null; rtc.close(); standUpRobotTime = null; }
  function toast(message, error = false) {
    $('toast').textContent = message;
    $('toast').className = 'visible' + (error ? ' error' : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { $('toast').className = ''; }, error ? 6500 : 3500);
  }
  function explain(error) { return error && error.message || String(error || '操作失败'); }
  function native(op, args = {}, timeout = 125000) {
    if (!window.DuckNative || typeof window.DuckNative.send !== 'function') return Promise.reject(new Error('请在 DUCK 安卓客户端中连接设备'));
    const id = nextId++;
    return new Promise((resolve, reject) => {
      // A user may browse the system picker for minutes. Native owns cancellation and the
      // upload's network timeout; don't announce failure while a later selection can still save.
      const timer = op === 'pickUpload' ? null : setTimeout(() => { pending.delete(id); reject(new Error('请求超时，请检查鸭子连接')); }, timeout);
      pending.set(id, { resolve, reject, timer });
      try { window.DuckNative.send(JSON.stringify({ id, op, ...args })); }
      catch (error) { pending.delete(id); clearTimeout(timer); reject(error); }
    });
  }
  window.duckNativeResult = message => {
    if (typeof message === 'string') { try { message = JSON.parse(message); } catch { return; } }
    const waiting = pending.get(message.id);
    if (!waiting) return;
    pending.delete(message.id);
    clearTimeout(waiting.timer);
    if (message.error) waiting.reject(new Error(typeof message.error === 'string' ? message.error : message.error.message || '设备操作失败'));
    else waiting.resolve(message.result);
  };
  window.duckNativeEvent = event => {
    if (typeof event === 'string') { try { event = JSON.parse(event); } catch { return; } }
    if (event.type === 'scanResult' && state.scanning) {
      state.devices = C.rankDevices([ ...state.devices, ...(event.devices || (event.device ? [event.device] : [])) ]);
      $('scanStatus').textContent = `正在扫描 · 发现 ${state.devices.length} 只`;
    } else if (event.type === 'scanDone') finishScan(event.devices, event.error || (event.cancelled ? '扫描已取消' : ''));
    else if (event.type === 'phoneSpeech') {
      if (!phoneSpeechTask || event.session !== phoneSpeechTask.session || !state.foreground) return;
      if (phoneSpeechTask.released && event.state !== 'processing') return;
      phoneSpeechTask.state = event.state;
      $('phoneSpeechStatus').textContent = event.state === 'loading' ? '正在加载内置语音模型，请保持按住，等“正在听”后再说话…' : event.state === 'processing' ? '正在识别整句话，请稍候…' : '正在听，请说一句话，松开后识别。';
      renderPhoneSpeech();
    }
    else if (event.type === 'updateProgress') { updater?.progress(event.progress); }
    else if (event.type === 'disconnected') {
      state.ble = false; state.bleAddress = ''; state.scanAt = 0; renderConnection();
      if ($('deviceDialog').open && !state.scanning && !state.connecting) renderDevices();
    }
    else if (event.type === 'networkLost') {
      if (state.powerBusy) { closeRtc(); state.online = false; renderConnection(); return; }
      const retry = (state.online || webReconnect) && !updater?.applying;
      if (retry) {
        beginWebReconnect(new Error(event.reason || '手机网络已断开或切换'));
        readPhoneNetwork(false).catch(() => {}); return;
      }
      disconnectLan(false);
      networkFailure(new Error(event.reason || '手机网络已断开或切换'), '手机网络变化');
      readPhoneNetwork(false).catch(() => {});
    }
    else if (event.type === 'pause') suspendControls();
    else if (event.type === 'resume') { state.foreground = !document.hidden; renderEnabled(); }
    else if (event.type === 'back' && $('updateDialog').open) { updateIntent = null; $('updateDialog').close(); }
    else if (event.type === 'back' && $('powerDialog').open && !state.powerBusy) $('powerDialog').close();
    else if (event.type === 'back' && $('wifiDialog').open && !state.wifiBusy) { $('wifiPassword').value = ''; $('wifiDialog').close(); }
    else if (event.type === 'error') toast(event.message || '设备连接错误', true);
  };
  async function request(method, path, body, phoneToken) {
    if (phoneToken) assertPhoneCommand(phoneToken);
    if (!state.online) throw new Error('请先连接鸭子');
    const epoch = sessionEpoch;
    if (state.modelTask && method !== 'GET' && !['/api/models/apply', '/api/control', '/api/audio/stop'].includes(path))
      throw new Error('模型配置正在更新，请等待板端确认。');
    if (!phoneToken && method !== 'GET' && path !== '/api/control') cancelPhoneInput('已切换操作，手机语音已取消。');
    if (standUpTask && method !== 'GET' && !['/api/control', '/api/system/power', '/api/audio/stop'].includes(path)) throw new Error('正在起身，请等待完成，或先停止 / 卸力');
    if (state.driveModeTask && method !== 'GET' && !['/api/control', '/api/system/power', '/api/audio/stop'].includes(path)) throw new Error('正在切换运动模式，请等待完成');
    if (updater?.applying && method !== 'GET' && !(path === '/api/control' && ['release', 'stop'].includes(body?.kind))) throw new Error('正在升级，控制已暂停');
    if (state.powerBusy && method !== 'GET' && path !== '/api/system/power') throw new Error('正在执行电源操作，请稍候');
    if (path === '/api/audio/play' && servos.locked) throw new Error('请先退出舵机调节，再播放声音');
    const result = state.mode === 'web'
      ? await webBackend.request(method, path, body)
      : await native('request', { method, path, ...(body === undefined ? {} : { body }), ...(phoneToken ? { phoneSession: phoneToken.session } : {}) });
    if (epoch !== sessionEpoch) throw new Error('连接已切换，已忽略旧请求结果');
    if (!result || result.ok === false) throw new Error(result && result.error || '鸭子没有返回有效数据');
    return result;
  }
  const post = (path, body, phoneToken) => {
    if (phoneToken) assertPhoneCommand(phoneToken);
    if (path === '/api/control') {
      if (!phoneToken && !['manual', 'release'].includes(body.kind)) cancelPhoneInput('已切换控制操作，手机语音已取消。');
      const operation = ++controlEpoch, epoch = sessionEpoch;
      if (['stop', 'relax'].includes(body.kind)) cancelStandUp(body.kind === 'relax' ? '已停止等待起身结果，正在请求卸力。' : '已停止等待起身结果，正在请求停止运动。');
      if (['stop', 'relax'].includes(body.kind) && state.driveModeTask) {
        state.driveModeTask = null; $('driveModeStatus').textContent = '已停止等待切换，请以当前模式回报为准。';
      }
      if (!state.online) return Promise.reject(new Error('请先连接鸭子'));
      if (state.modelTask && !['release', 'stop', 'relax'].includes(body.kind)) return Promise.reject(new Error('模型配置正在更新，请等待板端确认。'));
      if (standUpTask && !['release', 'stop', 'relax'].includes(body.kind)) return Promise.reject(new Error('正在起身，请等待完成，或先停止 / 卸力'));
      if (state.driveModeTask && !['mode', 'release', 'stop', 'relax'].includes(body.kind)) return Promise.reject(new Error('正在切换运动模式，请等待完成'));
      if (updater?.applying && !['release', 'stop'].includes(body.kind)) return Promise.reject(new Error('正在升级，控制已暂停'));
      if (state.powerBusy && body.kind !== 'release') return Promise.reject(new Error('正在执行电源操作，控制已暂停'));
      if (servos.locked && !['stop', 'release', 'relax'].includes(body.kind)) return Promise.reject(new Error('请先退出舵机调节，再执行动作'));
      if (!state.foreground && !['stop', 'release'].includes(body.kind)) return Promise.reject(new Error('控制已暂停，请回到前台重新操作'));
      const generation = body.kind === 'manual' ? manual.generation : null;
      const fromPhoneVoice = state.mode === 'web' && body.kind === 'manual' && centered() && Boolean(phoneMotion);
      return (state.mode === 'web' ? webBackend.control(body, { fromPhoneVoice }) : C.coordinatedControl(body, {
        rtc,
        envelope: async command => {
          const value = await native('controlEnvelope', { body: command, ...(phoneToken ? { phoneSession: phoneToken.session } : {}) });
          if (epoch !== sessionEpoch || (state.powerBusy && command.kind !== 'release') ||
              (command.kind === 'manual' && generation !== manual.generation)) throw new Error('控制已取消，旧指令不会继续发送');
          if (phoneToken) assertPhoneCommand(phoneToken);
          return value;
        },
        http: command => request('POST', path, command, phoneToken)
      })).catch(error => {
        if (!['manual', 'release'].includes(body.kind) && epoch === sessionEpoch && operation === controlEpoch && (!phoneToken || phoneCommandTask === phoneToken)) resetPads(phoneToken);
        throw error;
      });
    }
    return request('POST', path, body, phoneToken);
  };
  async function busy(button, task) {
    if (button.classList.contains('loading')) return;
    button.classList.add('loading');
    try { await task(); }
    catch (error) { toast(explain(error), true); }
    finally { button.classList.remove('loading'); renderEnabled(); }
  }
  function button(parent, text, className, callback) {
    const element = document.createElement('button');
    element.textContent = text;
    element.className = className;
    element.addEventListener('click', () => busy(element, callback));
    parent.appendChild(element);
    return element;
  }
  function empty(parent, text) {
    parent.replaceChildren();
    const element = document.createElement('p');
    element.className = 'empty';
    element.textContent = text;
    parent.appendChild(element);
  }
  function infoRow(parent, title, subtitle) {
    const row = document.createElement('div'); row.className = 'list-row';
    const label = document.createElement('div');
    const strong = document.createElement('strong'); strong.textContent = title;
    const small = document.createElement('small'); small.textContent = subtitle;
    label.append(strong, small); row.append(label); parent.append(row);
    return row;
  }
  function selectTab(tab) {
    if (tab !== 'control') { resetPads(); webBackend?.cancelMouth(); servos.release(); }
    document.querySelectorAll('.page').forEach(page => page.classList.toggle('active', page.id === `page-${tab}`));
    document.querySelectorAll('.bottom-nav [data-tab]').forEach(item => item.classList.toggle('active', item.dataset.tab === tab));
    window.scrollTo(0, 0);
    if (tab === 'settings' && state.online && !state.modelTask && !modelLibraryBusy()) refreshModels().catch(error => toast(explain(error), true));
  }
  document.querySelectorAll('[data-tab]').forEach(item => item.addEventListener('click', () => selectTab(item.dataset.tab)));
  $('chatToVoice').addEventListener('click', () => $('phoneSpeak').scrollIntoView({ block: 'center' }));
  function syncChat() {
    const esp = webBackend?.se9 || webBackend?.directJoystick || webBackend?.info?.platform === 'esp32s3';
    $('chatCard').hidden = Boolean(esp);
    $('phoneChatControls').hidden = Boolean(esp);
    chat.sync(state.online && !esp && state.loginEpoch === null && rtc.isOpen(), sessionEpoch, state.foreground && !document.hidden);
  }
  function renderEnabled() {
    syncChat();
    const updateBle = state.ble && (!state.bleSerial || !state.serial || state.bleSerial === state.serial);
    updater?.connection(state.serial || state.host, updateBle ? 'ble' : state.online && rtc.isOpen() ? 'lan' : null);
    const updating = Boolean(updater?.applying);
    document.querySelectorAll('[data-online]').forEach(item => { item.disabled = !state.online || state.powerBusy; });
    document.querySelectorAll('[data-ble]').forEach(item => { item.disabled = !state.ble; });
    $('disconnectDevice').disabled = !state.online && !state.ble && !state.networkBinding && !webReconnect;

    $('scanDevices').disabled = state.scanning || state.connecting;
    for (const id of ['reconnectWifi', 'dialogReconnectWifi']) {
      $(id).disabled = !state.ble || state.wifiBusy || state.connecting || state.powerBusy || updating
        || servos.calibrating || Boolean(state.modelTask) || (state.loginEpoch !== null && !webReconnect);
    }
    $('retryNetwork').disabled = (!state.ble && !state.host) || (state.loginEpoch !== null && !webReconnect) || state.wifiBusy;
    for (const id of ['saveWifi', 'refreshDuckWifi']) $(id).disabled = !state.ble || state.wifiBusy;
    if (state.wifiBusy) $('disconnectDevice').disabled = true;
    for (const item of document.querySelectorAll('.wifi-switch')) item.disabled = !state.ble || state.wifiBusy || item.classList.contains('current');
    for (const item of document.querySelectorAll('.wifi-forget')) item.disabled = state.wifiBusy;
    for (const id of ['skipWifi', 'closeWifiDialog']) $(id).disabled = state.wifiBusy;
    for (const id of ['wifiSsid', 'wifiPassword']) $(id).disabled = state.wifiBusy;
    document.querySelectorAll('.device-button').forEach(item => { item.disabled = state.connecting || item.classList.contains('selected'); });
    const limited = state.mode === 'web';
    const capabilities = webBackend && webBackend.capabilities || {};
    const se9 = state.online && webBackend?.se9;
    const upright = ['stand', 'walk'].includes(webBackend?.state?.policy) && Date.now() - webBackend.stateAt < 2500;
    $('refreshModels').disabled = !state.online || modelLibraryBusy() || Boolean(state.modelTask);
    const modelWrites = state.online && !modelLibraryBusy() && (!limited || capabilities.modelsManage)
      && !state.modelTask && !state.driveModeTask && !state.powerBusy && !updating && !servos.calibrating;
    $('uploadModel').disabled = !modelWrites;
    $('rollbackModel').disabled = !modelWrites || !state.models.rollback_available;
    $('modelPinField').hidden = !state.online || !limited || !capabilities.modelsManage;
    for (const item of document.querySelectorAll('#modelList button')) item.disabled = !modelWrites || item.dataset.protected === 'true';
    if (limited) {
      for (const [id, capability] of [['voiceToggle', 'voice'], ['detectionToggle', 'detection'], ['stopAudio', 'audioStop'], ['audioMouth', 'mouthAudio']]) {
        $(id).disabled = !state.online || !capabilities[capability];
      }
    }
    // 0.6.15 仅站稳后能联动。新固件和 Rust 扩展服务允许身体卸力时单独控制嘴部。
    const needsStand = se9 && !capabilities.idleMouthAudio && !upright;
    const canLink = state.online && (!limited || capabilities.mouthAudio) && !needsStand;
    $('audioMouth').disabled = !canLink;
    $('audioMouth').checked = Boolean(canLink && state.preferAudioMouth);
    $('uploadAudio').disabled = !state.online || Boolean(audioUploadTask) || state.audio.uploads !== true;
    $('refreshAudioLibrary').disabled = !state.online || Boolean(audioUploadTask);
    $('audioLibraryHint').textContent = se9 ? 'SE 九轴可直接播放下方八种内置声音，卸力时也能播放。'
      : audioUploadTask ? '正在选择、转换并上传音频，请等待完成…'
      : !state.online ? '连接后可导入和替换音频。' : state.audio.library_reason
      || (state.audio.uploads === true ? '点「替换」选择手机音频；固定声音可随时恢复内置版本。' : '当前板端尚不支持音频替换，请更新板端后刷新。');
    document.querySelectorAll('.audio-manage').forEach(item => {
      item.disabled = !state.online || state.powerBusy || Boolean(audioUploadTask) || state.audio.uploads !== true
        || (item.dataset.builtin === 'true' && state.audio.builtin_overrides !== true);
    });
    if (servos.locked) {
      document.querySelectorAll('[data-control]:not([data-control=relax])').forEach(item => { item.disabled = true; });
      for (const id of ['voiceToggle', 'audioMouth']) $(id).disabled = true;
    }
    $('extensionNotice').hidden = !state.online || !limited || Boolean(capabilities.modelsManage);
    $('extensionNotice').textContent = state.models.reason || '正在读取鸭子的模型管理能力…';
    $('connectionModeStatus').textContent = !state.online ? '默认连接鸭子的 8080 网页入口。' : limited ? '已连接网页控制 · 8080' : '已连接扩展服务 · 8081';
    for (const id of ['linearSpeed', 'turnSpeed', 'saveJoystickSpeed']) $(id).disabled = !state.online || state.loginEpoch !== null;
    const audio = state.status?.audio || state.audio;
    const mouthPlaying = Boolean(audio.playing && audio.mouth);
    for (const id of ['openMouth', 'closeMouth', 'shakeHead', 'nodHead'])
      $(id).disabled = !state.online || servos.locked || (se9 && (!upright || Boolean(standUpTask))) || (!se9 && id.endsWith('Head'));
    $('mouthHint').textContent = se9 ? (upright ? '张嘴后保持，点闭嘴或停止可合上。摇头、点头各两次后回中。' : '请先扶稳鸭子，起身站稳后再操作。')
      : mouthPlaying ? '点击张嘴或闭嘴会结束本次联动播放，再应用嘴部指令。' : '单独控制嘴巴，不会使身体起身。';
    $('audioMouthHint').textContent = limited && state.online && !capabilities.mouthAudio
      ? '当前板端只支持播放声音，无法自动联动嘴巴。'
      : needsStand ? '当前固件需先起身站稳才能联动嘴巴。'
      : state.preferAudioMouth ? '发声时张嘴，播放结束或停止后闭嘴。身体卸力时只驱动嘴部。'
      : '已关闭联动，下次只播放声音。';
    const canCheckPower = state.online && state.mode === 'service' && state.status?.control?.power_check_available === true;
    $('checkPowerIdle').hidden = !canCheckPower;
    $('powerStatus').hidden = !state.powerMessage && !canCheckPower;
    $('powerStatus').textContent = canCheckPower ? '电源操作结果待确认。请等待 15 秒，扶稳鸭子并卸力，再手动核验。' : state.powerMessage;
    if (state.powerBusy) {
      document.querySelectorAll('[data-online], [data-ble], .action-button, #builtinAudio button, #audioList button').forEach(item => { item.disabled = true; });
      for (const id of ['openDevices', 'bannerConnect', 'scanDevices', 'retryNetwork', 'lanConnect', 'disconnectDevice', 'confirmPower', 'cancelPower']) $(id).disabled = true;
    } else for (const id of ['openDevices', 'bannerConnect', 'lanConnect', 'confirmPower', 'cancelPower']) $(id).disabled = state.wifiBusy;
    if (updating) {
      document.querySelectorAll('[data-online], [data-ble], .action-button, #builtinAudio button, #audioList button').forEach(item => { item.disabled = true; });
      for (const id of ['openDevices', 'bannerConnect', 'scanDevices', 'retryNetwork', 'lanConnect', 'disconnectDevice']) $(id).disabled = true;
    }
    if (updater) {
      $('checkUpdate').disabled = !updater.transport || updater.busy || state.powerBusy || state.connecting;
      $('installUpdate').textContent = updater.canInstall ? '安装更新' : '连接蓝牙安装';
      $('installUpdate').disabled = updater.busy || state.powerBusy || state.connecting || servos.calibrating
        || (updater.canInstall && !updater.candidate);
    }
    if (standUpTask) {
      document.querySelectorAll('[data-control]:not([data-control=relax]), .action-button, #builtinAudio button, #audioList button').forEach(item => { item.disabled = true; });
      for (const id of ['zeroMotion', 'openMouth', 'closeMouth', 'voiceToggle', 'audioMouth', 'uploadAudio', 'installUpdate', 'detectionToggle']) $(id).disabled = true;
    }
    $('restartRobot').disabled = !state.foreground || !rtc.isOpen()
      || state.powerBusy || updating || servos.calibrating || state.loginEpoch !== null || state.connecting || state.wifiBusy;
    if (servos.calibrating) {
      for (const id of ['rebootDuck', 'shutdownDuck', 'quickShutdown']) $(id).disabled = true;
    }
    if (state.driveModeTask || state.modelTask) {
      document.querySelectorAll('[data-online], .action-button').forEach(item => { item.disabled = true; });
      $('restartRobot').disabled = true;
      $('stopMotion').disabled = !state.online;
      document.querySelectorAll('[data-control=relax]').forEach(item => { item.disabled = !state.online; });
    }
    const driveMode = state.status?.mode?.mode;
    if (state.online && driveMode === 'unknown' && !state.driveModeTask) {
      const reason = state.status?.models?.unavailable || state.status?.health?.reason || '';
      $('driveModeStatus').textContent = (reason ? reason + '。' : '') + '运动模式未确认，请托稳鸭子并先卸力，再按实际穿戴选择行走或轮滑。';
    }
    const modeUnavailable = Boolean(state.status?.models?.unavailable || state.status?.error
      || (state.status?.health?.healthy === false && state.status.health.reason));
    for (const [id, mode] of [['driveWalk', 'walk'], ['driveRoller', 'roller']]) {
      $(id).disabled = !state.online || !state.foreground || state.loginEpoch !== null || state.powerBusy || updating
        || Boolean(standUpTask) || Boolean(state.driveModeTask) || Boolean(state.modelTask) || servos.locked || state.status?.voice?.enabled !== false
        || state.status?.mode?.switching === true || (driveMode === mode && !modeUnavailable);
      $(id).setAttribute('aria-pressed', String(state.online && driveMode === mode));
    }
    $('stopTimedMotion').disabled = $('stopMotion').disabled;
    renderPhoneSpeech();
  }
  function renderConnection() {
    const se9 = state.online ? webBackend?.se9 : state.ble && state.bleSe9;
    document.body.classList.toggle('se9', Boolean(se9));
    const rust = state.online && (state.mode === 'service' || webBackend?.rust);
    $('duckEdition').textContent = se9 ? 'SE · ESP32-S3 · 9轴' : rust ? 'MicroDuck · Rust' : 'MICRODUCK';
    for (const button of document.querySelectorAll('[data-control="enable"]'))
      button.textContent = webBackend?.upstreamRust ? '启用策略' : '起身';
    $('expressionTitle').textContent = se9 ? '头部与嘴巴' : '嘴巴';
    $('duckName').textContent = state.name || '口袋遥控器';
    $('connectionLabel').textContent = state.online ? '已连接' : webReconnect?.waiting ? '等待 Wi-Fi' : webReconnect ? `自动重连 ${webReconnect.attempts}/10` : state.ble ? '蓝牙已连接' : '连接鸭子';
    $('connectionDot').className = 'dot' + (state.online ? ' online' : state.ble ? ' busy' : '');
    $('connectionBanner').hidden = state.online;
    $('systemBle').textContent = state.ble ? '已连接' : '未连接';
    $('systemName').textContent = state.name || '等待连接';
    $('systemSerial').textContent = `设备序列号 ${state.serial || '—'}`;
    $('systemIp').textContent = state.host || '—';
    $('nameInput').placeholder = state.name || '例如：小橙鸭';
    renderEnabled();
    renderActions();
    renderNetwork();
  }
  function isPin(pin) { return /^\d{6}$/.test(pin); }
  function validHost(host) {
    const parts = host.split('.');
    return parts.length === 4 && parts.every(part => /^(0|[1-9][0-9]{0,2})$/.test(part) && Number(part) <= 255);
  }
  async function login(host, pin = '', mode = state.settings.connectionMode, reconnectTask = null) {
    if (!reconnectTask) cancelWebReconnect();
    if (state.powerBusy || updater?.applying) throw new Error('正在升级或执行电源操作，请稍候');
    cancelStandUp('连接正在切换，起身结果未确认；连接后请检查鸭子状态。');
    state.powerMessage = ''; state.mouthAt = 0;
    pin = pin.trim();
    if (mode === 'service' && pin && !isPin(pin)) throw new Error('自定义服务 PIN 必须为 6 位数字；未设置过可留空');
    if (host && !validHost(host)) throw new Error('请输入鸭子的 IPv4 地址，例如 192.168.1.120');
    const expectedSerial = reconnectTask?.serial || (state.ble && /^[0-9a-f]{12}$/i.test(state.bleSerial || '')
      && host === firstIp(state.network) ? state.bleSerial : '');
    resetPads();
    const beforeRelease = sessionEpoch;
    const wasAdjusting = servos.locked;
    await servos.release();
    if (beforeRelease !== sessionEpoch || (reconnectTask && webReconnect !== reconnectTask)) throw new Error('连接已切换');
    if (state.online && !wasAdjusting) await post('/api/control', { kind: 'release' });
    if (beforeRelease !== sessionEpoch || (reconnectTask && webReconnect !== reconnectTask)) throw new Error('连接已切换');
    const epoch = ++sessionEpoch; state.loginEpoch = epoch; state.statusPending = null; state.online = false;
    diagnostics.stop();
    state.networkError = null; state.discoveryWarning = ''; state.connectionRoute = null;
    state.connectionPhase = mode === 'service' ? '8081 扩展服务入口' : '8080 网页入口';
    closeRtc(); state.camera = false; cameraState('相机未开启');
    renderConnection();
    let loginBinding = null;
    try {
      const result = await native('login', { mode, ...(mode === 'service' && pin ? { pin } : {}), ...(host ? { host } : {}) });
      loginBinding = Number.isInteger(result.networkGeneration) ? { host: result.host || host, generation: result.networkGeneration } : null;
      if (epoch !== sessionEpoch) throw new Error('连接已切换');
      state.host = result.host || host || state.host;
      if (state.modelTask && state.modelTask.host !== state.host) state.modelTask = null;
      state.mode = result.mode || mode;
      state.signallingPort = result.signallingPort || 8443;
      state.discoveryWarning = result.discoveryWarning || '';
      state.connectionRoute = result.network || null;
      if (state.connectionRoute?.transport === 'hotspot' || state.phoneNetwork?.transport === 'hotspot') {
        state.phoneNetwork = state.connectionRoute; state.phoneReason = '';
      }
      state.networkBinding = loginBinding;
      diagnostics.start(state.host); diagnostics.poll();
      $('hostInput').value = state.host;
      if (state.mode === 'web') {
        state.connectionPhase = `WebSocket / WebRTC 控制通道 · ${state.signallingPort}`; renderNetwork();
        rtc.connect(state.host, state.signallingPort);
        await rtc.waitOpen();
        if (epoch !== sessionEpoch) throw new Error('连接已切换');
        state.connectionPhase = '读取鸭子状态'; renderNetwork();
        const backend = webBackend = new window.DuckWebBackend(rtc,
          (method, path, body) => native('request', { method, path, ...(body === undefined ? {} : { body }), audioLibrary: true }),
          (method, path, body) => native('request', { method, path, ...(body === undefined ? {} : { body }),
            modelLibrary: true, ...(method === 'GET' ? {} : { modelPin: modelWritePin() }) },
          path === '/api/models/apply' ? 225000 : 125000));
        const initial = await backend.initialize();
        if (epoch !== sessionEpoch) throw new Error('连接已切换');
        if (expectedSerial && expectedSerial.toUpperCase() !== String(initial.serial || '').toUpperCase()) {
          closeRtc(); diagnostics.stop();
          throw new Error('目标 IP 的设备序列号与原鸭子不符，已禁止控制，请检查网络或重新选择鸭子。');
        }
        webBackend = backend;
        if (initial.serial) await native('setIdentity', { host: state.host, serial: initial.serial });
      } else webBackend = null;
      if (epoch !== sessionEpoch) throw new Error('连接已切换');
      state.online = true;
      state.connectionPhase = '读取鸭子状态'; renderNetwork();
      const initialized = webBackend?.directJoystick ? webBackend.status() : null;
      await refreshStatus(false, initialized);
      if (epoch !== sessionEpoch) throw new Error('连接已切换');
      const settings = await native('loadSettings', {}, 10000);
      if (epoch !== sessionEpoch) throw new Error('连接已切换');
      state.settings = C.settings(settings);
      state.settings.host = state.host; state.settings.connectionMode = state.mode;
      resetPads(); renderJoystickSpeed();
      $('connectionMode').value = state.mode; renderLayout(); renderActions();
      await Promise.all([refreshModels(), initialized ? renderAudio() : refreshAudio(), refreshDetection()]);
      if (epoch !== sessionEpoch) throw new Error('连接已切换');
    }
    catch (error) {
      if (epoch === sessionEpoch) {
        state.online = false;
        // A live mediad channel can restart robotd even when its status handshake fails.
        if (rtc.isOpen()) { webBackend?.close(); webBackend = null; servos.disconnect(); }
        else closeRtc();
        networkFailure(error, state.connectionPhase, host); renderConnection();
      }
      // Keep the selected Wi-Fi route for read-only diagnostics if WebRTC fails.
      // Explicit disconnect and network loss still release it.
      if (epoch !== sessionEpoch || !loginBinding) releaseNativeNetwork(loginBinding).catch(() => {});
      throw error;
    } finally {
      if (state.loginEpoch === epoch) state.loginEpoch = null;
      renderEnabled();
    }
    state.networkError = null; state.connectionPhase = '控制通道已连接';
    state.connectionPin = mode === 'service' ? pin : '';
    persistSettings();
    if (state.mode === 'service') rtc.connect(state.host, state.signallingPort);
    const rtcEpoch = rtc.epoch;
    rtc.waitOpen().then(() => { if (epoch === sessionEpoch && rtcEpoch === rtc.epoch && state.online && !servos.connected) servos.connect(webBackend?.directJoystick); }).catch(error => {
      if (epoch === sessionEpoch && rtcEpoch === rtc.epoch && state.online && state.loginEpoch === null) beginWebReconnect(error, state.mode === 'service');
    });
    renderConnection();
    toast(`已连接 ${state.name || 'DUCK'}`);
  }
  async function scan() {
    cancelWebReconnect();
    state.scanning = true; state.devices = [];
    $('scanStatus').textContent = '正在扫描 · 3 秒';
    if (state.ble && state.bleAddress) renderDevices();
    else empty($('deviceList'), '正在寻找附近的 DUCK…');
    renderEnabled();
    try {
      const result = await native('scan', {}, 20000);
      if (result && Array.isArray(result.devices) && state.scanning) finishScan(result.devices);
    } catch (error) {
      finishScan([], explain(error));
    }
  }
  function finishScan(devices, error = '') {
    if (!state.scanning) return;
    state.scanning = false;
    state.scanAt = Date.now();
    state.devices = C.rankDevices(devices || state.devices);
    renderDevices(error);
  }
  function renderDevices(error = '') {
    const active = state.ble && state.bleAddress ? { address: state.bleAddress, name: state.name } : null;
    const rows = C.rankDevices(state.devices, active);
    if (!state.scanning) $('scanStatus').textContent = error ? '扫描未完成' : `共 ${rows.length} 只鸭子`;
    const list = $('deviceList'); list.replaceChildren();
    if (error) empty(list, error);
    else if (!rows.length) empty(list, '未发现 DUCK\n请确认鸭子已开机且蓝牙可用，再次扫描。');
    for (const device of rows) {
      const item = button(list, '', 'device-button', async () => {
        const checkUpdateOnConnect = checkAfterBle;
        cancelWebReconnect();
        state.connecting = true; renderEnabled();
        $('deviceHelp').textContent = `正在连接 ${device.name}…`;
        try {
          resetPads();
          if (state.online) await post('/api/control', { kind: 'release' });
          cancelWebReconnect();
          const selectionEpoch = ++sessionEpoch; state.statusPending = null; state.loginEpoch = null; state.online = false; state.ble = false;
          diagnostics.stop();
          state.network = {}; state.duckNetworkAt = 0; state.networkError = null; state.wifiTarget = '';
          state.discoveryWarning = ''; state.connectionRoute = null; state.networkBinding = null; state.connectionPhase = '';
          closeRtc(); state.camera = false; cameraState('相机未开启'); renderConnection();
          const result = await native('connect', { address: device.address });
          if (selectionEpoch !== sessionEpoch) return;
          // The previous duck was absent from the last scan while its BLE link was open.
          if (state.bleAddress && state.bleAddress !== device.address) state.scanAt = 0;
          state.bleAddress = result.address || device.address;
          state.devices = state.devices.filter(d => d.address !== state.bleAddress);
          state.mode = state.settings.connectionMode; state.ble = true; state.name = result.name || result.system && result.system.name || device.name;
          state.bleSerial = state.serial = result.serial || result.system && result.system.serial || '';
          state.bleSe9 = window.DuckWebBackend.isSe9(result.system);
          setDuckNetwork(result.network || result.net || {}, '蓝牙');
          state.host = result.host || firstIp(state.network);
          $('deviceDialog').close(); renderConnection();
          if (checkUpdateOnConnect) updater.check();
          if (duckNeedsWifi()) {
            openWifiDialog(networkComparison());
            readPhoneNetwork(false).catch(() => {});
            return;
          }
          await readPhoneNetwork(false);
          if (selectionEpoch !== sessionEpoch || $('wifiDialog').open) return;
          if (ssidMismatch() || phoneNeedsWifi()) { openWifiDialog(networkComparison()); return; }
          if (state.host) {
            try { await login(state.host); $('deviceDialog').close(); }
            catch (error) {
              toast(`蓝牙已连接；局域网连接未完成：${explain(error)}`, true);
              openWifiDialog('蓝牙已连接，但局域网控制尚未连通。可检查下方网络，修改鸭子 Wi-Fi，或暂不修改后重试。');
            }
          } else openWifiDialog(networkComparison());
          $('deviceHelp').textContent = '蓝牙已连接，可在设置中修改名称和 Wi-Fi。';
        } finally {
          state.connecting = false; renderEnabled();
          if (state.ble && !state.online && $('wifiDialog').open) resumePairedWifi();
        }
      });
      const icon = document.createElement('span'); icon.className = 'device-icon'; icon.textContent = '◉';
      const label = document.createElement('div');
      const name = document.createElement('strong'); name.textContent = device.name;
      const address = document.createElement('small'); address.textContent = device.address;
      const rssi = document.createElement('div'); rssi.className = 'rssi';
      if (device.connected) {
        item.classList.add('selected');
        rssi.textContent = '蓝牙已连接';
      } else {
        rssi.textContent = `${device.rssi} dBm`;
        const quality = document.createElement('small'); quality.textContent = device.rssi > -60 ? '信号强' : device.rssi > -80 ? '信号中' : '信号弱';
        rssi.append(quality);
      }
      label.append(name, address); item.append(icon, label, rssi);
    }
    renderEnabled();
  }
  function firstIp(network) {
    const ip = network.ip4;
    if (Array.isArray(ip)) return String(ip[0] || '').split('/')[0];
    return typeof ip === 'string' ? ip.split('/')[0] : '';
  }
  function duckSsid() { return typeof state.network.ssid === 'string' ? state.network.ssid : ''; }
  function phoneSsid() { return state.phoneNetwork && typeof state.phoneNetwork.ssid === 'string' ? state.phoneNetwork.ssid : ''; }
  function networkState(value) { return ({ connected: '已连接', connecting: '正在连接', disconnected: '未连接', unavailable: '不可用' })[value] || '状态未报告'; }
  function routeName(value) { return ({ wifi: 'Wi-Fi', hotspot: '本机热点', cellular: '移动网络', ethernet: '以太网', vpn: 'VPN', loopback: '本机回环', none: '无可用网络' })[value] || '网络类型未报告'; }
  function duckNeedsWifi() { return !firstIp(state.network) || ['connecting', 'disconnected', 'unavailable'].includes(state.network.state); }
  function phoneTarget() { return state.online ? state.host : firstIp(state.network) || state.host; }
  function onHotspot() {
    return state.phoneNetwork?.transport === 'hotspot' && state.phoneNetwork.target === phoneTarget() && state.phoneNetwork.connected !== false;
  }
  function suggestedSsid() { return onHotspot() ? '' : phoneSsid() || duckSsid() || state.wifiTarget || ''; }
  function ssidMismatch() { return Boolean(!onHotspot() && duckSsid() && phoneSsid() && state.phoneNetwork.connected !== false && duckSsid() !== phoneSsid()); }
  function phoneNeedsWifi() {
    // Android selects the phone hotspot for matching clients, even with cellular uplink.
    return state.phoneNetwork?.transport === 'cellular' && state.phoneNetwork.target === phoneTarget();
  }
  function networkComparison() {
    if (onHotspot()) return state.online ? '已通过本机热点连接鸭子，控制通道已验证。' : '将通过本机热点验证控制连接，请保持热点开启。';
    if (duckNeedsWifi()) return '可通过蓝牙让鸭子连接本机热点或 Wi-Fi，等待鸭子取得 IP。';
    if (phoneNeedsWifi()) return '鸭子已联网，手机没有到它的 Wi-Fi 路由。请让手机加入鸭子的网络，或把鸭子切到本机热点。';
    if (ssidMismatch()) return '手机与鸭子连接的 Wi-Fi 不同，仍可通过蓝牙给鸭子配网。';
    if (duckSsid() && phoneSsid()) return state.online ? 'Wi-Fi 名称相同；控制通道已实际验证连通。' : 'Wi-Fi 名称相同，但不代表处于同一局域网或一定互通；将继续验证真实控制通道。';
    return '手机 Wi-Fi 名称未知，不据此判断是否同网；鸭子网络信息仍可通过蓝牙查看。';
  }
  function setDuckNetwork(value, source) {
    if (!value || typeof value !== 'object') return;
    // net.status is a snapshot. Missing signal, SSID or IP must not inherit a previous value.
    state.network = { ...value };
    state.duckNetworkAt = Date.now(); state.networkSource = source; state.networkEpoch = sessionEpoch;
    const ip = firstIp(state.network);
    // A network report must not retarget an active control session, including an empty IP.
    if (ip && !state.online && !state.networkBinding && state.loginEpoch === null) { state.host = ip; $('hostInput').value = ip; }
    renderNetwork();
  }
  function renderWifiSignal() {
    // BLE-only reports are manual snapshots. The 8081 bridge can return cached data on error.
    const current = state.networkSource === '蓝牙'
      ? state.ble && (!state.online || state.bleSerial === state.serial)
      : state.online && state.networkEpoch === sessionEpoch && state.status?.network
        && !(state.mode === 'service' && (state.status.error || state.status.telemetry_stale));
    const reading = current && Date.now() - state.duckNetworkAt < 6500 ? C.wifiSignal(state.network) : '—';
    for (const id of ['duckWifiSignal', 'systemWifiSignal', 'dialogDuckWifiSignal']) $(id).textContent = reading;
  }
  function renderNetwork() {
    const known = state.ble || Boolean(state.host) || state.duckNetworkAt > 0;
    $('networkCard').hidden = !known;
    const duck = duckSsid() || '未报告 SSID';
    const duckAddress = `${networkState(state.network.state)} · ${firstIp(state.network) || '未取得 IP'}`;
    const phone = onHotspot() ? '本机热点' : phoneSsid() || '名称未知';
    const phoneInfo = state.phoneNetwork;
    const phoneAddress = phoneInfo ? `${routeName(phoneInfo.transport)} · ${phoneInfo.ip4 || 'IP 未报告'}` : '尚未读取';
    for (const id of ['duckWifiName', 'dialogDuckSsid']) $(id).textContent = duck;
    for (const id of ['duckWifiAddress', 'dialogDuckNetwork']) $(id).textContent = duckAddress;
    for (const id of ['phoneWifiName', 'dialogPhoneSsid']) $(id).textContent = phone;
    for (const id of ['phoneWifiAddress', 'dialogPhoneNetwork']) $(id).textContent = phoneAddress;
    $('systemWifi').textContent = duck;
    renderWifiSignal();
    $('systemIp').textContent = firstIp(state.network) || (state.ble && !state.online ? '' : state.host) || '—';
    $('duckNetworkUpdated').textContent = state.duckNetworkAt ? `鸭子信息最近由${state.networkSource}读取：${new Date(state.duckNetworkAt).toLocaleTimeString()}` : '鸭子网络信息尚未读取';
    $('networkComparison').textContent = networkComparison() + (state.loginEpoch !== null ? ` 正在验证：${state.connectionPhase}。` : '');
    $('wifiComparison').textContent = `鸭子：${duck} · ${duckAddress}。手机：${phone}。${state.phoneReason || networkComparison()}`;
    $('requestedWifi').hidden = !state.wifiTarget;
    $('requestedWifi').textContent = state.wifiTarget ? `本次申请连接：${state.wifiTarget}（实际连接状态以上方鸭子回报为准）` : '';
    $('networkError').hidden = !state.networkError;
    if (state.networkError) {
      const phase = state.networkError.phase;
      const label = phase.includes('8080') ? (/超时|拒绝|无响应|timed out|refused/i.test(state.networkError.message) ? '网页服务未响应' : '网页入口检查失败')
        : /WebSocket|WebRTC/.test(phase) ? 'WS / WebRTC 控制通道未就绪'
        : phase.includes('读取鸭子状态') ? '鸭子状态读取失败' : '连接未完成';
      $('networkErrorTitle').textContent = `${label} · ${phase}`;
      $('networkErrorMessage').textContent = `本次连接目标 IP：${state.networkError.host || '未取得'}\n${state.networkError.message}`
        + (state.discoveryWarning ? `\n8080 入口诊断：${state.discoveryWarning}` : '')
        + (state.connectionRoute ? `\n连接路由：${routeName(state.connectionRoute.transport)} · ${state.connectionRoute.ip4 || 'IP 未报告'}` : '');
    }
    $('networkDiagnostics').hidden = !state.discoveryWarning;
    $('networkDiscoveryWarning').textContent = state.discoveryWarning;
    $('wifiResult').hidden = !state.wifiMessage;
    $('wifiResult').textContent = state.wifiMessage;
    $('wifiResult').className = 'wifi-result' + (state.wifiMessageError ? ' error' : state.wifiBusy ? ' busy' : '');
    for (const item of document.querySelectorAll('.wifi-switch')) {
      const current = state.network.state === 'connected' && !duckNeedsWifi() && item.dataset.ssid === duckSsid();
      item.classList.toggle('current', current);
      item.querySelector('b').textContent = current ? '已连接' : '切换';
      item.disabled = !state.ble || state.wifiBusy || current;
    }
  }
  function networkFailure(error, phase, host = state.host) {
    state.networkError = { message: explain(error), phase, host: host || firstIp(state.network) };
    renderNetwork();
  }
  async function releaseNativeNetwork(binding) {
    if (!binding) return;
    if (state.networkBinding === binding) state.networkBinding = null;
    await native('releaseNetwork', binding, 10000);
  }
  function disconnectLan(releaseBinding = true, keepDiagnostics = false) {
    cancelWebReconnect();
    if (!keepDiagnostics) diagnostics.stop();
    cancelStandUp('连接已断开，起身结果未确认；重新连接后请检查鸭子状态。');
    const binding = state.networkBinding; if (!keepDiagnostics) state.networkBinding = null;
    resetPads(); servos.release();
    sessionEpoch++; state.statusPending = null; state.loginEpoch = null; state.online = false; state.status = null;
    closeRtc(); state.camera = false; manual.suspend();
    cameraState('局域网控制未连接'); renderConnection(); renderStatus();
    return releaseBinding && !keepDiagnostics ? releaseNativeNetwork(binding).catch(() => {}) : Promise.resolve();
  }
  function cancelWebReconnect(abort = true) {
    const task = webReconnect;
    if (!task) return;
    clearTimeout(task.timer);
    webReconnect = null;
    if (abort) {
      if (task.rtcOnly) { rtc.close(); servos.disconnect(); }
      else {
        // A native/RTC login may still finish after the user takes over.
        sessionEpoch++; state.loginEpoch = null; state.statusPending = null;
        state.online = false; state.status = null;
        closeRtc(); manual.suspend();
      }
      state.connectionPhase = '已停止自动重连';
    }
    renderConnection();
  }
  function pairedEsp32() {
    return state.ble && /^[0-9a-f]{12}$/i.test(state.bleSerial || '');
  }
  function resumePairedWifi() {
    if (pairedEsp32() && !state.online && !webReconnect && state.loginEpoch === null
        && !$('deviceDialog').open && state.settings.connectionMode === 'web') beginWebReconnect();
  }
  function beginWebReconnect(error, rtcOnly = false) {
    const paired = !rtcOnly && pairedEsp32() && state.mode === 'web'
      && (!state.serial || state.serial.toUpperCase() === state.bleSerial.toUpperCase());
    if (state.powerBusy || state.connecting || state.scanning || state.wifiBusy || updater?.applying || (!paired && !validHost(state.host))) return;
    let attempts = 0;
    if (webReconnect) {
      if (rtcOnly || !webReconnect.rtcOnly) return;
      // Losing the whole network extends the same outage, not its retry budget.
      attempts = webReconnect.attempts;
      cancelWebReconnect();
    }
    const target = state.host, preview = state.camera, mode = state.mode, pin = state.connectionPin;
    const serial = webBackend?.directJoystick ? webBackend.info.serial : paired ? state.bleSerial : '';
    if (!rtcOnly) disconnectLan(false, true);
    else { resetPads(); servos.disconnect(); }
    if (error) networkFailure(error, '控制连接中断', target);
    const task = webReconnect = { host: target, serial, mode, pin, preview, rtcOnly, attempts, timer: null, inFlight: false };
    const schedule = (waiting = false) => {
      if (webReconnect !== task) return;
      if (task.attempts >= 10) {
        cancelWebReconnect();
        networkFailure(new Error('已尝试 10 次，自动重连已停止。请检查鸭子网络或服务后点击“连接”或“扫描”。'), '自动重连', task.host);
        toast('自动重连 10 次未成功，已停止。', true);
        return;
      }
      task.waiting = waiting;
      state.connectionPhase = waiting ? '等待 Wi-Fi 恢复' : `2 秒后自动重连 ${task.attempts + 1}/10；点击连接或扫描可取消`;
      renderConnection();
      task.timer = setTimeout(attempt, waiting ? 5000 : 2000);
    };
    const attempt = async () => {
      if (webReconnect !== task) return;
      if (!state.foreground || document.hidden) { task.timer = setTimeout(attempt, 2000); return; }
      if (state.powerBusy || state.connecting || state.scanning || state.wifiBusy || updater?.applying) { cancelWebReconnect(); return; }
      task.attempts++; task.inFlight = true;
      renderConnection();
      try {
        if (task.rtcOnly) {
          rtc.connect(task.host, state.signallingPort);
          await rtc.waitOpen();
        } else {
          // Never try the previous lease while BLE says the paired duck has no IP.
          if (paired && !state.ble && !validHost(task.host)) { cancelWebReconnect(); return; }
          if (paired && state.ble) {
            if (state.bleSerial.toUpperCase() !== task.serial.toUpperCase()) { cancelWebReconnect(); return; }
            const report = await native('bleRpc', { method: 'net.status', params: {} }, 8000);
            if (webReconnect !== task) return;
            if (!state.ble || state.bleSerial.toUpperCase() !== task.serial.toUpperCase()) { cancelWebReconnect(); return; }
            setDuckNetwork(report, '蓝牙');
            task.host = firstIp(report);
            if (validHost(task.host)) await readPhoneNetwork(false);
            if (webReconnect !== task) return;
            if (!state.ble || state.bleSerial.toUpperCase() !== task.serial.toUpperCase()) { cancelWebReconnect(); return; }
            if (!state.foreground || document.hidden || duckNeedsWifi() || !validHost(task.host) || ssidMismatch() || phoneNeedsWifi()) {
              task.attempts--; schedule(true); return;
            }
          }
          if (!validHost(task.host)) { cancelWebReconnect(); return; }
          await login(task.host, task.pin, task.mode, task);
        }
        if (webReconnect !== task) return;
        cancelWebReconnect(false);
        if (paired && $('wifiDialog').open && !state.wifiSsidEdited && !$('wifiPassword').value) $('wifiDialog').close();
        if (task.preview) setCamera(true);
        toast('控制连接已恢复；运动保持归零，请重新操作。');
      } catch (failure) {
        if (webReconnect !== task) return;
        networkFailure(failure, `第 ${task.attempts} 次自动重连`, task.host);
        schedule();
      } finally { task.inFlight = false; }
    };
    schedule();
  }
  async function readPhoneNetwork(requestPermission) {
    const epoch = ++phoneReadEpoch;
    try {
      const host = phoneTarget();
      const value = await native('wifiInfo', { ...(validHost(host) ? { host } : {}), ...(requestPermission ? { requestPermission: true } : {}) }, 30000);
      if (epoch !== phoneReadEpoch) return;
      state.phoneNetwork = value || { ssid: '' };
      state.phoneReason = state.phoneNetwork.reason || '';
    } catch (error) { if (epoch !== phoneReadEpoch) return; state.phoneNetwork = { ssid: '', connected: false }; state.phoneReason = `手机网络名称不可读：${explain(error)}，可手动填写。`; }
    if ($('wifiDialog').open && !state.wifiSsidEdited && !state.wifiBusy) $('wifiSsid').value = suggestedSsid();
    renderNetwork();
  }
  function showWifiProfiles(ssids = []) {
    const list = $('wifiProfiles');
    list.replaceChildren();
    $('wifiHistory').hidden = !ssids.length;
    $('wifiCount').textContent = ssids.length + ' / 5';
    for (const ssid of ssids) {
      const row = document.createElement('div');
      row.className = 'wifi-row';
      const select = button(row, '', 'wifi-switch', () => saveWifi(ssid));
      select.dataset.ssid = ssid;
      const name = document.createElement('span');
      name.textContent = ssid;
      select.append(name, document.createElement('b'));
      const forget = button(row, '忘记', 'wifi-forget', async () => {
        if (state.wifiBusy || !window.confirm(`从本机删除「${ssid}」的配网记录？鸭子当前的连接不受影响。`)) return;
        try {
          const result = await native('forgetWifiProfile', { ssid });
          showWifiProfiles(result.ssids);
        } catch { toast('删除本机 Wi-Fi 记录失败，请重试', true); }
      });
      forget.setAttribute('aria-label', '忘记 ' + ssid);
      list.appendChild(row);
    }
    renderNetwork(); renderEnabled();
  }
  function openWifiDialog(reason = '') {
    if (!state.ble) { toast('请先通过蓝牙连接鸭子，再修改鸭子 Wi-Fi。', true); return; }
    resetPads();
    if ($('deviceDialog').open) $('deviceDialog').close();
    if (!$('wifiDialog').open) {
      $('wifiSsid').value = suggestedSsid();
      $('wifiPassword').value = ''; state.wifiSsidEdited = false; state.wifiMessage = ''; state.wifiMessageError = false;
      $('skipWifi').textContent = '暂不修改';
      showWifiProfiles();
      $('wifiDialog').showModal();
      $('wifiDialog').scrollTop = 0;
      native('wifiProfiles').then(result => showWifiProfiles(result.ssids))
        .catch(() => toast('本机 Wi-Fi 记录读取失败，仍可手动配网', true));
    }
    $('wifiDialogReason').textContent = reason || networkComparison();
    renderNetwork(); renderEnabled();
  }
  async function refreshDuckNetwork() {
    const epoch = sessionEpoch, device = state.bleSerial;
    const value = await native('bleRpc', { method: 'net.status', params: {} });
    if (epoch !== sessionEpoch || !state.ble || device !== state.bleSerial) throw new Error('蓝牙连接已切换');
    setDuckNetwork(value, '蓝牙'); renderConnection();
    return value;
  }
  async function connectReportedWifi(report, device) {
    await readPhoneNetwork(false);
    if (!state.ble || state.bleSerial !== device || firstIp(state.network) !== firstIp(report))
      throw new Error('蓝牙设备或 IP 已变化，请刷新网络状态');
    if (ssidMismatch() || phoneNeedsWifi()) {
      state.wifiMessage = `鸭子已连接「${report.ssid}」 · IP ${firstIp(report)}。${networkComparison()}`;
      renderNetwork();
      return;
    }
    state.wifiMessage = '正在验证局域网控制连接…'; renderNetwork();
    await login(firstIp(report), '', state.settings.connectionMode);
    state.wifiMessage = 'Wi-Fi 和遥控已连接';
    if ($('wifiDialog').open) $('wifiDialog').close();
    toast(state.wifiMessage);
  }
  async function reconnectWifi() {
    if (!state.ble || state.wifiBusy) return;
    const device = state.bleSerial;
    cancelWebReconnect();
    state.wifiBusy = true; state.wifiMessageError = false;
    state.wifiMessage = '正在通过蓝牙读取鸭子的 Wi-Fi…';
    renderNetwork(); renderEnabled();
    try {
      let report = await refreshDuckNetwork();
      if (state.online && rtc.isOpen() && !duckNeedsWifi() && state.host === firstIp(report) && Date.now() - state.lastStatusAt < 6500) {
        toast('Wi-Fi 和遥控已连接'); state.wifiMessage = 'Wi-Fi 和遥控已连接'; return;
      }
      await disconnectLan();
      if (!state.ble || state.bleSerial !== device) throw new Error('蓝牙连接已切换');
      if (duckNeedsWifi() && pairedEsp32()) {
        state.wifiMessage = '正在查找鸭子保存的 Wi-Fi…'; renderNetwork();
        const scan = await native('bleRpc', { method: 'net.scan', params: {} });
        report = await refreshDuckNetwork();
        if (duckNeedsWifi()) {
          const ssid = scan.networks?.find(ap => ap.saved === true && ap.ssid)?.ssid;
          if (!ssid) throw new Error('未找到鸭子保存的 Wi-Fi，请开启对应热点或修改鸭子 Wi-Fi');
          state.wifiMessage = `正在重连「${ssid}」…`; renderNetwork();
          const result = await native('bleRpc', { method: 'net.connect', useDeviceProfile: true, params: { ssid } });
          report = await refreshDuckNetwork();
          if (result.outcome !== 'connected' || report.ssid !== ssid)
            throw new Error('鸭子未能重新接入保存的 Wi-Fi，请检查热点或重新配网');
        }
      }
      if (duckNeedsWifi() || !validHost(firstIp(report))) throw new Error('鸭子还未取得 IP，请检查热点或修改鸭子 Wi-Fi');
      await connectReportedWifi(report, device);
      if (!state.online) toast(state.wifiMessage);
    } catch (error) {
      state.wifiMessage = explain(error); state.wifiMessageError = true;
      networkFailure(error, '重连 Wi-Fi', firstIp(state.network)); toast(state.wifiMessage, true);
    } finally {
      state.wifiBusy = false; renderNetwork(); renderEnabled();
      if (state.bleSerial === device) resumePairedWifi();
    }
  }
  for (const id of ['reconnectWifi', 'dialogReconnectWifi'])
    $(id).onclick = () => busy($(id), reconnectWifi);
  async function retryNetwork() {
    if (state.ble) {
      if (!$('reconnectWifi').disabled) await reconnectWifi();
      return;
    }
    cancelWebReconnect();
    await readPhoneNetwork(false);
    const host = state.host || $('hostInput').value.trim();
    if (!host) throw new Error('请先填写鸭子 IP');
    await login(host, '', state.mode);
  }
  function openDevices() {
    checkAfterBle = false;
    cancelWebReconnect(); resetPads(); webBackend?.cancelMouth(); servos.release();
    if (!$('deviceDialog').open) $('deviceDialog').showModal();
    if (!state.scanning && !state.connecting) {
      if (!state.scanAt || Date.now() - state.scanAt > 15000) scan();
      else renderDevices();
    }
  }
  $('openDevices').onclick = openDevices;
  $('bannerConnect').onclick = openDevices;
  $('closeDevices').onclick = () => $('deviceDialog').close();
  $('deviceDialog').onclose = () => { checkAfterBle = false; };
  $('scanDevices').onclick = () => scan();
  $('showLan').onclick = () => { $('deviceDialog').close(); selectTab('settings'); $('hostInput').focus(); };
  $('disconnectDevice').onclick = () => busy($('disconnectDevice'), async () => {
    cancelWebReconnect();
    sessionEpoch++; state.loginEpoch = null;
    resetPads();
    if (state.online) await post('/api/control', { kind: 'stop' }).catch(() => {});
    await native('disconnect');
    diagnostics.stop();
    sessionEpoch++; state.statusPending = null;
    closeRtc(); state.camera = false; state.online = false; state.ble = false; state.status = null;
    state.name = ''; state.serial = ''; state.bleSerial = ''; state.host = ''; state.connectionPin = '';
    state.network = {}; state.duckNetworkAt = 0; state.networkError = null; state.wifiTarget = ''; state.networkBinding = null;
    cameraState('相机未开启'); renderConnection(); renderStatus();
    $('deviceHelp').textContent = '连接已断开，可再次选择鸭子。';
    if ($('deviceDialog').open && !state.scanning) scan();
  });
  $('lanConnect').onclick = () => busy($('lanConnect'), async () => {
    const pin = $('lanPin').value.trim();
    await login($('hostInput').value.trim(), pin, $('connectionMode').value);
    $('lanPin').value = ''; $('lanAdvanced').open = false; selectTab('control');
  });
  $('connectionMode').onchange = () => { $('lanPin').disabled = $('connectionMode').value !== 'service'; };
  $('readPhoneWifi').onclick = () => busy($('readPhoneWifi'), async () => {
    await readPhoneNetwork(true);
    if (state.ble && (ssidMismatch() || phoneNeedsWifi())) openWifiDialog(networkComparison());
  });
  $('openWifiSettings').onclick = () => busy($('openWifiSettings'), () => native('openWifiSettings'));
  $('networkPhoneSettings').onclick = () => busy($('networkPhoneSettings'), () => native('openWifiSettings'));
  $('dialogPhoneSettings').onclick = () => busy($('dialogPhoneSettings'), () => native('openWifiSettings'));
  for (const id of ['configureWifi', 'editNetworkWifi', 'fixNetworkWifi']) $(id).onclick = () => openWifiDialog();
  $('retryNetwork').onclick = () => busy($('retryNetwork'), retryNetwork);
  for (const id of ['skipWifi', 'closeWifiDialog']) $(id).onclick = () => { if (!state.wifiBusy) { $('wifiPassword').value = ''; $('wifiDialog').close(); } };
  $('wifiDialog').addEventListener('close', () => { $('wifiPassword').value = ''; });
  $('wifiSsid').addEventListener('input', () => { state.wifiSsidEdited = true; });
  $('wifiDialog').addEventListener('cancel', event => { if (state.wifiBusy) event.preventDefault(); else $('wifiPassword').value = ''; });
  $('refreshDuckWifi').onclick = () => busy($('refreshDuckWifi'), async () => {
    try { await refreshDuckNetwork(); state.wifiMessage = '已从鸭子刷新网络状态。'; state.wifiMessageError = false; }
    catch (error) { state.wifiMessage = explain(error); state.wifiMessageError = true; }
    renderNetwork();
  });
  $('saveName').onclick = () => busy($('saveName'), async () => {
    const name = $('nameInput').value.trim();
    if (!name) throw new Error('请输入鸭子的蓝牙名称');
    await native('bleRpc', { method: 'system.setName', params: { name } });
    state.name = name; renderConnection(); toast('鸭子名称已更新');
  });
  async function saveWifi(savedSsid) {
    if (state.wifiBusy || !state.ble) return;
    const device = state.bleSerial;
    const useSaved = savedSsid !== undefined;
    let resume = false;
    const ssid = useSaved ? savedSsid : $('wifiSsid').value;
    const psk = useSaved ? '' : $('wifiPassword').value;
    $('wifiPassword').value = '';
    if (useSaved) { $('wifiSsid').value = ssid; state.wifiSsidEdited = true; }
    state.wifiBusy = true; state.wifiMessageError = false;
    $('skipWifi').textContent = '暂不修改';
    $('wifiDialogReason').textContent = '';
    state.wifiMessage = `正在通过蓝牙让鸭子连接「${ssid}」…`; renderNetwork(); renderEnabled();
    $('wifiResult').scrollIntoView({block: 'nearest'});
    try {
      if (!ssid.trim()) throw new Error('请输入 Wi-Fi 名称');
      if (psk && psk.length < 8) throw new Error('Wi-Fi 密码至少需要 8 位，请重新输入');
      resetPads();
      if (state.online) await post('/api/control', { kind: 'stop' }).catch(() => {});
      await disconnectLan();
      if (!state.ble || state.bleSerial !== device) throw new Error('蓝牙连接已变更，请重新选择鸭子');
      state.network = {}; state.host = ''; $('hostInput').value = ''; state.duckNetworkAt = 0;
      state.networkError = null; state.discoveryWarning = ''; state.connectionRoute = null;
      state.wifiTarget = ssid; renderNetwork();
      let result, failure, report;
      try { result = await native('bleRpc', { method: 'net.connect', useSaved, params: { ssid, ...(psk ? { psk } : {}) } }); }
      catch (error) { failure = error; }
      if (result?.ssids) showWifiProfiles(result.ssids);
      if (!state.ble || state.bleSerial !== device) throw new Error('蓝牙已断开，请重新连接后刷新鸭子网络状态');
      try { report = await refreshDuckNetwork(); }
      catch (error) { if (!failure) failure = error; }
      if (failure) throw failure;
      if (!result || result.outcome !== 'connected') {
        const reasons = { bad_key: 'Wi-Fi 密码不正确，请重新输入', not_found: '鸭子未发现此 Wi-Fi，请核对名称或靠近路由器', timeout: '连接或获取 IP 超时，可以重试', unsupported: '此 Wi-Fi 的安全类型暂不支持' };
        throw new Error(reasons[result && result.reason] || '鸭子未连接到所选 Wi-Fi，请核对信息后重试');
      }
      resume = !report || report.state !== 'connected' || !firstIp(report);
      if (report?.state !== 'connected' || report.ssid !== ssid || !firstIp(report))
        throw new Error('尚未确认鸭子已连接目标 Wi-Fi 并取得 IP，请刷新鸭子网络状态');
      resume = true;
      $('skipWifi').textContent = '完成';
      try { await connectReportedWifi(report, device); }
      catch (error) {
        state.wifiMessage = `鸭子已接入「${ssid}」，遥控尚未连通。${explain(error)}`;
        state.wifiMessageError = true;
      }
      if (result.profileWarning) toast('本机保存 Wi-Fi 失败，下次需重新输入', true);
      if (!state.online) state.wifiSsidEdited = false;
    } catch (error) {
      state.wifiMessage = explain(error); state.wifiMessageError = true;
      networkFailure(error, '蓝牙 Wi-Fi 配网');
    } finally {
      $('wifiPassword').value = ''; state.wifiBusy = false; renderNetwork(); renderEnabled();
      if ($('wifiDialog').open) $('wifiResult').scrollIntoView({block: 'nearest'});
      if (resume && state.bleSerial === device) resumePairedWifi();
    }
  }
  $('wifiForm').onsubmit = event => { event.preventDefault(); saveWifi(); };

  function renderPhoneSpeech() {
    const task = phoneSpeechTask;
    $('phoneSpeak').textContent = task ? task.released ? '正在识别…' : '松开识别' : '按住说话';
    $('phoneSpeak').classList.toggle('listening', Boolean(task && !task.released));
    $('phoneSpeak').disabled = !state.online || !state.foreground || state.powerBusy || Boolean(state.modelTask) || Boolean(updater?.applying) || servos.locked || state.loginEpoch !== null;
    $('phoneCancel').hidden = !task;
    $('phoneLanguage').disabled = Boolean(task) || !state.online || state.loginEpoch !== null;
  }
  function stopPhoneMotion(message, task = phoneMotion) {
    if (!task || phoneMotion !== task) return;
    clearTimeout(task.timer); phoneMotion = null;
    manual.reset(); drawPads();
    if (message && !phoneSpeechTask) $('phoneSpeechStatus').textContent = message;
  }
  function cancelPhoneInput(message, preserve) {
    const keepCommand = preserve && phoneCommandTask === preserve;
    if (!phoneSpeechTask && !phoneMotion && !phoneCommandTask) return;
    if (!keepCommand) {
      if (phoneCommandTask) {
        native('phoneSpeechCancel', { session: phoneCommandTask.session }, 5000).catch(() => {});
        webBackend?.cancelManual();
        webBackend?.cancelMouth();
        webBackend?.cancelPendingAudio();
      }
      phoneGeneration++; phoneCommandTask = null;
    }
    const task = phoneSpeechTask; phoneSpeechTask = null;
    if (task) native('phoneSpeechCancel', { session: task.session }, 5000).catch(() => {});
    stopPhoneMotion();
    $('phoneSpeechStatus').textContent = message;
    renderPhoneSpeech();
  }
  function assertPhoneCommand(task) {
    if (phoneCommandTask !== task || task.epoch !== sessionEpoch || !state.online || !state.foreground || !centered())
      throw new Error('连接或控制状态已变化，语音指令已取消。');
  }
  function availableButton(id) {
    if ($(id).disabled) throw new Error('当前状态暂不能执行此操作，请查看对应功能的提示。');
  }
  function voiceOptions() {
    return { ...state.settings.voice, turnSpeed: state.settings.turnSpeed,
      maxLinearSpeed: state.mode === 'service' ? .3 : .4, maxLateralSpeed: .1 };
  }
  async function drainPhoneMotion(token) {
    resetPads(token);
    if (manual.pending) await manual.pending.catch(() => {});
    while (manual.releasing) { assertPhoneCommand(token); await new Promise(resolve => setTimeout(resolve, 20)); }
    assertPhoneCommand(token);
  }
  async function startPhoneMove(command, token) {
    if (standUpTask || servos.locked || state.stopLatched || state.requireCenter || state.rearmPending) throw new Error('请先完成起身或退出舵机调节，并松手回中解除停止状态。');
    if (voiceBlocksManual()) throw new Error('网页模式移动前，请先通过功能页关闭板载语音控制。');
    const previous = phoneMotion ? { velocity: { ...phoneMotion.velocity }, mode: phoneMotion.mode } : { velocity: { vx: 0, vy: 0, vyaw: 0 }, mode: 'idle' };
    if (command.kind === 'speed' && !previous.velocity.vx && !previous.velocity.vy && !previous.velocity.vyaw) {
      const status = await request('GET', '/api/status'); assertPhoneCommand(token);
      previous.standing = !status.telemetry_stale && status.health?.healthy === true && status.health?.imu?.ready === true
        && status.health?.torque_off === false && ['stand', 'walk'].includes(status.state?.policy)
        && status.state?.safety?.limp !== true && status.state?.safety?.fallen !== true;
    }
    const plan = window.DuckPhoneVoice.planMovement(command, previous, voiceOptions());
    await drainPhoneMotion(token);
    const task = { epoch: sessionEpoch, ...plan, until: 0, timer: null };
    phoneMotion = task;
    if (plan.durationMs !== null) {
      task.until = performance.now() + plan.durationMs;
      task.timer = setTimeout(() => stopPhoneMotion('本次语音移动已结束，运动已归零。', task), plan.durationMs);
    }
    drawPads(); manual.tick();
    const v = plan.velocity;
    return `VX ${v.vx.toFixed(2)} · VY ${v.vy.toFixed(2)} · 转向 ${v.vyaw.toFixed(2)}；${plan.mode === 'timed' ? `${(plan.durationMs / 1000).toFixed(2)} 秒后归零` : '持续执行，直到停止或手动接管'}${plan.limited ? '（已按当前连接速度上限限制）' : ''}。`;
  }
  async function setPhonePosture(target, token) {
    if (servos.locked || standUpTask) throw new Error('姿态动作正在处理，或尚未退出舵机调节。');
    await drainPhoneMotion(token);
    const task = { epoch: sessionEpoch, timer: null };
    standUpTask = task; renderEnabled(); renderActions(); drawPads();
    const options = { current: () => phoneCommandTask === token && standUpTask === task && token.epoch === sessionEpoch && state.online && state.foreground,
      progress: message => { if (standUpTask === task) standUpMessage(message); } };
    try {
      if (!rtc.isOpen()) throw new Error('请等待网页控制通道连接，再设置目标姿态。');
      if (state.mode === 'service') {
        const status = await request('GET', '/api/status'); assertPhoneCommand(token);
        if (status.voice?.enabled !== false) throw new Error('扩展服务姿态操作前，请先通过功能页关闭板载语音。');
      }
      const result = state.mode === 'web' ? await webBackend.setPosture(target, options)
        : await window.DuckWebBackend.setPosture(rtc, target, options);
      assertPhoneCommand(token);
      const message = result.unchanged ? (target === 'sit' ? '已确认处于坐姿，保持当前姿态。' : '已确认站立，无需重复起身。')
        : target === 'sit' ? '板端已进入坐姿，请确认鸭子实际姿态。' : '板端已确认站起。';
      standUpMessage(message); return message;
    } finally {
      if (standUpTask === task) { standUpTask = null; renderEnabled(); renderActions(); drawPads(); }
    }
  }
  async function executePhoneCommand(command, token) {
    assertPhoneCommand(token);
    if (state.powerBusy || state.modelTask || updater?.applying || state.loginEpoch !== null) throw new Error('请等待当前操作完成。');
    if (document.querySelector('dialog[open]')) throw new Error('请先处理当前窗口；电源操作需要点按确认。');
    switch (command.kind) {
      case 'move': case 'speed': return startPhoneMove(command, token);
      case 'control': {
        const kind = command.control;
        if (kind === 'stand' || kind === 'sit') return setPhonePosture(kind, token);
        if (kind === 'mouth_open' || kind === 'mouth_close') {
          availableButton(kind === 'mouth_open' ? 'openMouth' : 'closeMouth');
          await post('/api/control', { kind: 'mouth', open: kind === 'mouth_open' ? 1 : 0 }, token);
          if (state.mode === 'service' || webBackend?.capabilities.audioStop) await refreshAudio().catch(() => {});
        } else {
          cancelStandUp('已切换控制操作，原姿态结果未确认。');
          await drainPhoneMotion(token); await servos.release(); assertPhoneCommand(token);
          const result = await post('/api/control', { kind }, token);
          assertPhoneCommand(token);
          acceptControl(result.control); await refreshStatus();
        }
        return `${command.label}指令已发送。`;
      }
      case 'action': {
        const action = C.ACTIONS.find(item => item.id === command.action), slot = state.models.slots?.[action?.slot];
        if (!slot || ![slot.id, slot.path].some(value => typeof value === 'string' && value.trim() && value.trim().toLowerCase() !== 'none') || standUpTask || servos.locked)
          throw new Error('此动作未配置模型，或当前状态不允许执行动作。');
        await drainPhoneMotion(token);
        await post('/api/control', { kind: 'action', action: command.action }, token); return `${command.label}指令已发送。`;
      }
      case 'sound':
        if (standUpTask || servos.locked || !(state.audio.tags || []).includes(command.tag)) throw new Error('当前状态不能播放此声音。');
        await post('/api/audio/play', { tag: command.tag, mouth: $('audioMouth').checked }, token);
        if (state.mode === 'web') state.webSoundPlayed = !webBackend?.capabilities.audioStop;
        await refreshAudio(); return `${command.label}请求已发送。`;
      case 'audioStop': availableButton('stopAudio'); await post('/api/audio/stop', {}, token); await refreshAudio(); return '已停止播放。';
      case 'power': openPowerDialog(command.action); return '请在窗口中点按确认；语音确认不会执行电源操作。';
      default: throw new Error('没有匹配的语音指令。');
    }
  }
  async function beginPhoneSpeech(pointerId) {
    if (phoneSpeechTask || $('phoneSpeak').disabled || !state.foreground || !centered() || document.querySelector('dialog[open]')) return;
    if (phoneCommandTask) cancelPhoneInput('已取消上一条未完成的语音操作。');
    const task = { session: `phone-${++phoneGeneration}`, epoch: sessionEpoch, pointerId, released: false, state: 'loading' };
    phoneSpeechTask = task;
    $('phoneTranscript').hidden = true;
    $('phoneSpeechStatus').textContent = '保持按住，等“正在听”后说一句话，松开识别。'; renderPhoneSpeech();
    try {
      const result = await native('phoneSpeechStart', { session: task.session, language: state.settings.voice.language }, 120000);
      if (phoneSpeechTask !== task || task.epoch !== sessionEpoch || !state.foreground || !state.online) return;
      if (!task.released || !result || result.session !== task.session || typeof result.text !== 'string') throw new Error('没有收到松开后的完整识别结果，未执行指令。');
      $('phoneTranscript').hidden = false; $('phoneTranscript').textContent = `识别结果：${result.text}`;
      const route = window.DuckPhoneVoice.routeSpeech(result.text, voiceOptions());
      if (route.kind === 'reject') {
        $('phoneSpeechStatus').textContent = route.reason === 'invalid_parameter'
          ? '口令参数无效或超出范围，未执行，也未发给小智。' : '没有识别到有效内容，请重试。';
        return;
      }
      if (route.kind === 'chat') {
        if ($('chatCard').hidden) {
          $('phoneSpeechStatus').textContent = '口令未匹配，未执行操作。请查看指令表和语音参数。'; return;
        }
        if (!rtc.isOpen() || document.hidden || $('phoneSpeak').disabled || document.querySelector('dialog[open]')) {
          $('phoneSpeechStatus').textContent = '当前无法使用小智，本次未发送。'; return;
        }
        $('phoneSpeechStatus').textContent = chat.submitSpeech(route.text) || '已转到小智对话，请查看下方状态。';
        return;
      }
      const command = route.command;
      phoneSpeechTask = null; renderPhoneSpeech();
      phoneCommandTask = task;
      $('phoneSpeechStatus').textContent = `已识别“${command.label}”，正在处理…`;
      const message = await executePhoneCommand(command, task);
      if (phoneCommandTask === task && task.epoch === sessionEpoch && state.foreground) $('phoneSpeechStatus').textContent = message;
    } catch (error) {
      if ((phoneSpeechTask === task || phoneCommandTask === task) && task.epoch === sessionEpoch && state.foreground) {
        $('phoneSpeechStatus').textContent = explain(error); toast(explain(error), true);
      }
    } finally {
      if (phoneSpeechTask === task) { phoneSpeechTask = null; native('phoneSpeechCancel', { session: task.session }, 5000).catch(() => {}); }
      if (phoneCommandTask === task) phoneCommandTask = null;
      renderPhoneSpeech();
    }
  }
  function finishPhoneSpeech(pointerId) {
    const task = phoneSpeechTask;
    if (!task || task.pointerId !== pointerId || task.released) return;
    task.released = true;
    $('phoneSpeechStatus').textContent = task.state === 'listening' ? '已松开，正在识别…' : '录音尚未准备好，已取消；请重新按住。';
    renderPhoneSpeech();
    native('phoneSpeechFinish', { session: task.session }, 5000).catch(error => {
      if (phoneSpeechTask === task) cancelPhoneInput(explain(error));
    });
  }
  const speechButton = $('phoneSpeak');
  speechButton.addEventListener('pointerdown', event => {
    if (event.button !== 0 || phoneSpeechTask || speechButton.disabled) return;
    event.preventDefault(); speechButton.setPointerCapture(event.pointerId); beginPhoneSpeech(event.pointerId);
  });
  speechButton.addEventListener('pointerup', event => { event.preventDefault(); finishPhoneSpeech(event.pointerId); });
  for (const type of ['pointercancel', 'lostpointercapture']) speechButton.addEventListener(type, event => {
    if (phoneSpeechTask?.pointerId === event.pointerId && !phoneSpeechTask.released) cancelPhoneInput('已取消本次录音，运动已归零。');
  });
  speechButton.addEventListener('keydown', event => {
    if (![' ', 'Enter'].includes(event.key)) return;
    event.preventDefault(); if (!event.repeat) beginPhoneSpeech('keyboard');
  });
  speechButton.addEventListener('keyup', event => { if ([' ', 'Enter'].includes(event.key)) { event.preventDefault(); finishPhoneSpeech('keyboard'); } });
  speechButton.addEventListener('contextmenu', event => event.preventDefault());
  speechButton.addEventListener('blur', () => { if (phoneSpeechTask?.pointerId === 'keyboard' && !phoneSpeechTask.released) cancelPhoneInput('已取消本次录音。'); });
  $('phoneCancel').onclick = () => cancelPhoneInput('已取消本次识别，运动已归零。');
  $('phoneLanguage').onchange = async () => {
    cancelPhoneInput('识别语言已切换，旧指令已取消。');
    state.settings = C.settings({ ...state.settings, voice: { ...state.settings.voice, language: $('phoneLanguage').value } });
    await persistSettings();
  };
  for (const command of [...window.DuckPhoneVoice.commands, ...window.DuckPhoneVoice.templates]) {
    const row = document.createElement('tr'), phrase = document.createElement('td'), label = document.createElement('td');
    phrase.textContent = command.phrases.join(' / '); label.textContent = command.label;
    row.append(phrase, label); $('phoneVoiceCommands').append(row);
  }
  native('phoneSpeechInfo', {}, 5000).then(info => {
    if (info.available === false) $('phoneSpeechEngine').textContent = '内置识别模型不可用，请重新安装完整 APK。';
  }).catch(() => {});

  const positions = { move: { x: 0, y: 0 }, turn: { x: 0, y: 0 } };
  const pointerIds = { move: null, turn: null };
  let pausedStick = null;
  function pauseEsp32Stick(issue) {
    // Send zero on the same deadline as a hard stop. Retain touch capture
    // briefly, but neither a late reply nor a stationary finger can restart it.
    const pause = pausedStick = { origin: { ...positions }, until: performance.now() + 400, ready: false };
    positions.move = { x: 0, y: 0 }; positions.turn = { x: 0, y: 0 };
    drawPads();
    $('manualStatus').textContent = '确认中断，正在归零';
    setTimeout(() => {
      if (pausedStick === pause && !pause.ready) manualError(new Error(issue));
    }, 400);
  }
  function manualError(error) {
    resetPads(); toast(`手动控制已停止：${explain(error)}`, true);
  }
  const manual = new C.ManualSender(async body => {
    const epoch = sessionEpoch, generation = manual.generation;
    const result = await post('/api/control', body);
    if (epoch === sessionEpoch && generation === manual.generation) {
      if (body.kind === 'release' && pausedStick && performance.now() < pausedStick.until) {
        pausedStick.ready = true;
        $('manualStatus').textContent = '已收到归零确认，滑动继续';
      }
      if (body.kind === 'manual' && !centered())
        $('manualStatus').textContent = result.skipped ? '响应慢，已跳过本次输入' : '松手归零';
      acceptControl(result.control);
    }
    return result;
  }, manualError, () => {
    if (state.mode === 'web' && webBackend) { webBackend.cancelManual(); return true; }
    // The service rejects older sequence numbers across both RTC and HTTP.
    return state.mode === 'service';
  }, () => state.mode === 'web' && webBackend && !phoneMotion ? webBackend.joystickWindow() : 1);
  function centered() { return pointerIds.move == null && pointerIds.turn == null; }
  function voiceBlocksManual() {
    return state.mode === 'web' && state.status && state.status.voice && state.status.voice.enabled
      && !(webBackend && webBackend.capabilities.voiceManualArbitration);
  }
  function drawPads() {
    for (const [which, padId] of [['move', 'movePad'], ['turn', 'turnPad']]) {
      const p = positions[which]; const pad = $(padId); const knob = pad.querySelector('.knob');
      knob.style.left = `${50 + p.x * 38}%`; knob.style.top = `${50 + p.y * 38}%`;
      pad.classList.toggle('active', pointerIds[which] != null);
      pad.setAttribute('aria-valuetext', p.x || p.y ? `横向 ${p.x.toFixed(2)}，纵向 ${p.y.toFixed(2)}` : '已回中');
    }
    const v = phoneMotion && centered() ? phoneMotion.velocity : C.velocity(positions.move, positions.turn, state.settings);
    $('moveValue').textContent = `VX ${v.vx.toFixed(2)} · VY ${v.vy.toFixed(2)}`;
    $('turnValue').textContent = `YAW ${v.vyaw.toFixed(2)}`;
    manual.allowed = state.online && !standUpTask && !state.driveModeTask && !state.modelTask && !state.powerBusy && !updater?.applying && state.loginEpoch === null && state.foreground && !servos.locked && !voiceBlocksManual() && !state.requireCenter && !state.rearmPending && !state.stopLatched;
    if (phoneMotion && !manual.allowed) { stopPhoneMotion('控制条件已变化，语音移动已归零；请重新说出指令。'); return; }
    // The document uses right-positive lateral velocity; the robot wire uses left-positive.
    manual.set(phoneMotion && centered() ? { ...v, vy: -v.vy } : v);
  }
  function resetPads(phoneToken) {
    pausedStick = null;
    cancelPhoneInput('已归零，手机语音已取消。', phoneToken);
    for (const which of ['move', 'turn']) {
      const pad = $(which === 'move' ? 'movePad' : 'turnPad');
      const pointer = pointerIds[which]; pointerIds[which] = null;
      if (pointer != null && pad.hasPointerCapture(pointer)) pad.releasePointerCapture(pointer);
      positions[which] = { x: 0, y: 0 };
    }
    drawPads(); manual.reset();
    state.requireCenter = false;
    $('manualStatus').textContent = '松手归零';
  }
  function acceptControl(control) {
    if (!control) return;
    const wasLatched = state.stopLatched;
    state.stopLatched = Boolean(control.stop_latched);
    if (state.stopLatched && !wasLatched) {
      state.requireCenter = true;
      positions.move = { x: 0, y: 0 }; positions.turn = { x: 0, y: 0 };
      manual.suspend(); drawPads();
      $('manualStatus').textContent = '已停止，请松手回中后再推';
      toast('停止指令已生效。请松开摇杆回中，再推动恢复手动控制。');
    }
  }
  async function rearmManual() {
    state.rearmPending = true;
    try {
      const result = await post('/api/control', { kind: 'release' });
      acceptControl(result.control);
      if (centered()) state.requireCenter = false;
      $('manualStatus').textContent = '已回中，可重新推动';
    } catch (error) { toast(explain(error), true); }
    finally { state.rearmPending = false; }
  }
  for (const which of ['move', 'turn']) {
    const pad = $(which === 'move' ? 'movePad' : 'turnPad');
    const read = event => {
      const p = C.padPoint(event.clientX, event.clientY, pad.getBoundingClientRect());
      const point = which === 'turn' ? { x: p.x, y: 0 } : p;
      if (pausedStick) {
        if (!pausedStick.ready) { pausedStick.origin[which] = point; return; }
        const origin = pausedStick.origin[which];
        if (Math.hypot(point.x - origin.x, point.y - origin.y) < .12) return;
        pausedStick = null;
        $('manualStatus').textContent = '松手归零';
      }
      positions[which] = point;
      drawPads();
    };
    pad.addEventListener('pointerdown', event => {
      event.preventDefault();
      cancelPhoneInput('摇杆已接管，手机语音已取消。');
      if (!state.foreground) return;
      if (!state.online) { toast('请先连接鸭子'); return; }
      if (state.modelTask) { toast('模型配置正在更新，请等待板端确认。'); return; }
      if (standUpTask) { toast('正在起身，请等待完成，或先停止 / 卸力'); return; }
      if (state.driveModeTask) { toast('正在切换运动模式，请等待完成'); return; }
      if (state.powerBusy) return;
      if (state.loginEpoch !== null) { toast('正在读取这只鸭子的速度设置，请稍候'); return; }
      if (servos.locked) { toast('请先退出舵机调节，再使用摇杆'); return; }
      if (voiceBlocksManual()) { toast('当前网页接口无法同时仲裁语音和摇杆，请先关闭语音控制，或连接扩展服务。', true); return; }
      if (pointerIds[which] != null) return;
      pointerIds[which] = event.pointerId; pad.setPointerCapture(event.pointerId);
      if (state.requireCenter || state.rearmPending || state.stopLatched) {
        state.requireCenter = true;
        $('manualStatus').textContent = '已停止，请松手回中后再推';
        return;
      }
      read(event); manual.tick();
    });
    pad.addEventListener('pointermove', event => {
      if (pointerIds[which] === event.pointerId && !state.requireCenter && !state.rearmPending && !state.stopLatched) read(event);
    });
    const release = event => {
      if (pointerIds[which] !== event.pointerId) return;
      pointerIds[which] = null; positions[which] = { x: 0, y: 0 };
      if (pad.hasPointerCapture(event.pointerId)) pad.releasePointerCapture(event.pointerId);
      if (centered() && state.requireCenter) rearmManual();
      else if (centered()) { pausedStick = null; $('manualStatus').textContent = '松手归零'; }
      if (pausedStick) return;
      drawPads();
      if (!centered()) manual.tick();
    };
    for (const event of ['pointerup', 'pointercancel', 'lostpointercapture']) pad.addEventListener(event, release);
  }
  setInterval(() => {
    if (phoneMotion && phoneMotion.until && performance.now() >= phoneMotion.until) stopPhoneMotion('本次语音移动已结束，运动已归零。');
    const issue = webBackend?.joystickIssue();
    if (issue) {
      if (webBackend.steeringEsp32 && rtc.isOpen() && manual.sent && !centered() && state.foreground && !document.hidden)
        pauseEsp32Stick(issue);
      else manualError(new Error(issue));
      return;
    }
    manual.tick();
  }, 100);
  function suspendControls() {
    state.foreground = false;
    chat.suspend();
    cancelStandUp('APP 已离开前台，已停止等待起身结果；回到前台后请检查鸭子状态。');
    webBackend?.stopSkill();
    webBackend?.cancelMouth();
    servos.release('APP 已离开前台，已取消所有舵机勾选。');
    resetPads();
  }
  window.addEventListener('blur', suspendControls);
  window.addEventListener('focus', () => { state.foreground = !document.hidden; renderEnabled(); });
  document.addEventListener('visibilitychange', () => { if (document.hidden) suspendControls(); else { state.foreground = true; renderEnabled(); } });
  $('zeroMotion').onclick = () => busy($('zeroMotion'), async () => { resetPads(); await rearmManual(); });
  $('stopMotion').onclick = () => busy($('stopMotion'), async () => { cancelStandUp('已停止等待起身结果，正在请求停止运动。'); resetPads(); await servos.release(); const result = await post('/api/control', { kind: 'stop' }); acceptControl(result.control); await refreshStatus(); toast('运动已停止；语音保持监听'); });
  $('stopTimedMotion').onclick = () => $('stopMotion').click();
  function standUpMessage(message, failed = false) {
    $('standUpStatus').textContent = message;
    $('standUpStatus').classList.add('reported');
    $('standUpStatus').style.color = failed ? 'var(--red)' : '';
  }
  function cancelStandUp(message) {
    if (!standUpTask) return;
    clearTimeout(standUpTask.timer);
    standUpTask = null;
    webBackend?.cancelStandUp();
    standUpMessage(message);
    drawPads(); renderEnabled(); renderActions();
  }
  function finishStandUp(task, message, failed = false) {
    if (standUpTask !== task) return;
    cancelStandUp(message);
    standUpMessage(message, failed);
    if (failed) toast(message, true);
  }
  function waitForStandUpResult(task, remaining) {
    clearTimeout(task.timer);
    const delay = remaining === undefined ? 14000 : Math.min(remaining * 1000 + 2000, 2147483647);
    const timeout = task.basicEnable ? '未确认策略启用，请检查鸭子状态，不会自动重发。' : '未确认起身完成，请检查鸭子状态，不会自动重发。';
    task.timer = setTimeout(() => finishStandUp(task, timeout, true), delay);
  }
  function observeStandUp(robot) {
    if (!robot || !Number.isFinite(robot.t) || (standUpRobotTime !== null && robot.t <= standUpRobotTime)) return;
    standUpRobotTime = robot.t;
    const task = standUpTask;
    if (!task || !task.submitted) return;
    if (robot.policy === 'standup' || robot.safety?.fall?.recovery_active) {
      task.sawStandUp = true;
      const remaining = robot.safety?.fall?.recovery_remaining_s;
      if (Number.isFinite(remaining) && remaining >= 0) {
        standUpMessage(`起身中，剩余 ${remaining.toFixed(1)} 秒`);
        waitForStandUpResult(task, remaining);
      } else {
        standUpMessage('起身中，请保持支撑，等待板端完成。');
      }
    } else if ((task.sawStandUp || task.basicEnable && task.accepted) && ['stand', 'walk'].includes(robot.policy)
        && !robot.safety?.limp && !robot.safety?.fallen) {
      task.completed = true;
      if (task.accepted) finishStandUp(task, task.basicEnable ? '策略已启用，请松手回中后重新推动摇杆。' : '起身完成，请松手回中后重新推动摇杆。');
    } else if (task.sawStandUp && ['protection', 'limp', 'held', 'none'].includes(robot.policy)) {
      finishStandUp(task, robot.policy === 'protection' ? '起身未完成：板端触发保护，请查看系统状态。' : '起身过程已中断，请检查鸭子状态。', true);
    }
  }
  async function startStandUp() {
    if (standUpTask) return;
    if (state.modelTask) throw new Error('模型配置正在更新，请等待板端确认。');
    if (state.driveModeTask) throw new Error('正在切换运动模式，请等待完成');
    if (!state.online || !state.foreground || state.loginEpoch !== null) throw new Error('请在前台连接鸭子并等待连接完成');
    if (state.powerBusy || updater?.applying || servos.locked) throw new Error('请先结束电源、升级或舵机调节操作');
    const task = { epoch: sessionEpoch, submitted: false, accepted: false, sawStandUp: false, completed: false, timer: null };
    task.basicEnable = webBackend?.upstreamRust;
    standUpTask = task;
    const current = () => standUpTask === task && task.epoch === sessionEpoch && state.online && state.foreground;
    manual.suspend(); resetPads(); renderEnabled(); renderActions();
    standUpMessage(task.basicEnable ? '正在准备启用策略，请扶稳鸭子。' : '正在准备起身，请扶稳鸭子。');
    try {
      // Drain an already queued release before enabling; it must not arrive after the new command.
      if (manual.pending) await manual.pending.catch(() => {});
      while (manual.releasing && current()) await new Promise(resolve => setTimeout(resolve, 20));
      if (!current()) return;
      const options = {
        current,
        progress: message => { if (current() && !task.sawStandUp) standUpMessage(message); },
        submitted: () => {
          if (!current()) return;
          task.submitted = true;
          standUpMessage(task.basicEnable ? '已请求启用策略，等待板端状态…' : '起身请求已发送，等待板端起身状态…');
          waitForStandUpResult(task);
        }
      };
      if (state.mode === 'web') await webBackend.standUp(options);
      else {
        if (!rtc.isOpen()) throw new Error('起身需要网页控制通道，请等待连接或重连鸭子；未发送旧版初始化指令');
        const status = await request('GET', '/api/status');
        if (!current()) return;
        if (status.voice?.enabled !== false) throw new Error('扩展服务起身前，请先关闭板载语音控制');
        await post('/api/control', { kind: 'release' });
        if (!current()) return;
        await window.DuckWebBackend.standUp((method, params) => rtc.rpc(method, params), options);
      }
      if (!current()) return;
      task.accepted = true;
      if (task.completed) finishStandUp(task, '起身完成，请松手回中后重新推动摇杆。');
      else if (!task.sawStandUp) standUpMessage(task.basicEnable ? '板端已接受请求，正在确认策略是否启用。' : '板端已接受请求，等待起身状态；尚未确认完成。');
    } catch (error) {
      if (!current()) return;
      const detail = explain(error);
      const message = /safety protection latched/i.test(detail)
        ? `板端仍处于保护锁定，起身未确认：${detail}。请检查系统状态与板端版本。`
        : `起身未完成：${detail}`;
      finishStandUp(task, message, true);
    }
  }
  async function restartRobot() {
    if (state.modelTask) throw new Error('模型配置正在更新，请等待板端确认。');
    if (state.powerBusy) return;
    if (!state.foreground || !rtc.isOpen() || state.loginEpoch !== null || state.connecting || state.wifiBusy)
      throw new Error('请在前台连接鸭子的 WebRTC 控制通道后再初始化');
    if (updater?.applying) throw new Error('正在升级，请等待完成');
    state.powerBusy = true;
    cancelWebReconnect();
    manual.suspend();
    cancelStandUp('正在重启 robotd，已取消旧起身请求。');
    resetPads();
    webBackend?.close(); servos.disconnect();
    const epoch = sessionEpoch;
    standUpMessage('正在请求重启 robotd，请保持支撑…');
    renderEnabled();
    try {
      const result = await rtc.rpc('system.restartRobot', {}, 10000);
      if (epoch !== sessionEpoch) return;
      if (result?.accepted !== true) throw new Error(result?.error || result?.reason || '板端未确认接受重启请求');
      standUpMessage('robotd 重启请求已提交，正在自动重连（每 2 秒一次，最多 10 次）。连接恢复后请检查硬件状态，再点“起身”。');
    } catch (error) {
      if (epoch === sessionEpoch) {
        const reason = error.code === -32601 ? '板端尚不支持 system.restartRobot，请更新 mediad、configd 和服务配置' : explain(error);
        standUpMessage(`重启未确认：${reason}。将自动重连以检查状态；重启指令不会自动重发。`, true);
      }
    } finally {
      // Keep the data channel open until its reply; never disconnect a newer session.
      state.powerBusy = false;
      if (epoch === sessionEpoch) beginWebReconnect();
      renderConnection(); renderStatus();
    }
  }
  async function switchDriveMode(mode) {
    if (state.modelTask) throw new Error('模型配置正在更新，请等待板端确认。');
    if (!['walk', 'roller'].includes(mode)) throw new Error('运动模式无效');
    if (!state.online || !state.foreground || state.loginEpoch !== null) throw new Error('请在前台连接鸭子并等待连接完成');
    if (state.driveModeTask || standUpTask || servos.locked || state.powerBusy || updater?.applying) throw new Error('请先结束当前控制操作');
    if (state.status?.voice?.enabled !== false) throw new Error('切换运动模式前请先关闭板载语音控制');
    const task = { epoch: sessionEpoch }, label = mode === 'roller' ? '轮滑（rollers）' : '行走';
    state.driveModeTask = task;
    const current = () => state.driveModeTask === task && task.epoch === sessionEpoch && state.online && state.foreground && !state.powerBusy;
    manual.suspend(); resetPads(); renderEnabled(); renderActions();
    $('driveModeStatus').textContent = `正在准备切换为${label}…`;
    try {
      if (manual.pending) await manual.pending.catch(() => {});
      while (manual.releasing && current()) await new Promise(resolve => setTimeout(resolve, 20));
      if (!current()) return;
      const result = await post('/api/control', { kind: 'mode', mode });
      if (!current()) return;
      if (result.mode_switch?.accepted !== true) throw new Error('板端未确认接受模式切换；不会自动重发');
      $('driveModeStatus').textContent = `已接受${label}请求，等待模型加载完成…`;
      const deadline = Date.now() + 20000;
      while (current() && Date.now() < deadline) {
        await refreshStatus();
        if (!current()) return;
        const status = state.status;
        const error = status?.error || status?.models?.unavailable || (status?.health?.healthy === false && status.health.reason);
        if (status?.mode?.switching !== true && error) throw new Error(error);
        if (status?.mode?.switching !== true && status?.mode?.mode === mode && status.telemetry_stale === false) {
          $('driveModeStatus').textContent = `已切换为${label}，可重新推动摇杆。`;
          return;
        }
        await new Promise(resolve => setTimeout(resolve, 500));
      }
      if (current()) throw new Error('20 秒内未确认模式切换完成，请检查板端状态；不会自动重发');
    } catch (error) {
      if (current()) { $('driveModeStatus').textContent = `切换未确认：${explain(error)}`; throw error; }
    } finally {
      if (state.driveModeTask === task) {
        if (!current()) $('driveModeStatus').textContent = '切换等待已取消，请重新连接后查看当前模式。';
        state.driveModeTask = null; renderEnabled(); renderActions(); drawPads();
      }
    }
  }
  for (const [id, mode] of [['driveWalk', 'walk'], ['driveRoller', 'roller']]) $(id).onclick = () => busy($(id), () => switchDriveMode(mode));
  document.querySelectorAll('[data-control]').forEach(item => {
    item.onclick = () => busy(item, async () => {
      if (item.dataset.control === 'init') return restartRobot();
      if (item.dataset.control === 'enable') return startStandUp();
      cancelStandUp('已停止等待起身结果，正在请求卸力。');
      resetPads(); if (item.dataset.control === 'relax') await servos.release();
      await post('/api/control', { kind: item.dataset.control }); await refreshStatus();
    });
  });
  for (const [id, open] of [['openMouth', 1], ['closeMouth', 0]]) $(id).onclick = () => busy($(id), async () => {
    await post('/api/control', { kind: 'mouth', open });
    if (state.mode === 'service' || webBackend?.capabilities.audioStop) await refreshAudio().catch(() => {});
    toast(`${open ? '张嘴' : '闭嘴'}指令已发送；角度以实时回报为准`);
  });
  for (const [id, action] of [['shakeHead', 'shake'], ['nodHead', 'nod']]) $(id).onclick = () => busy($(id), async () => {
    if (!webBackend?.se9) return;
    await post('/api/control', { kind: 'gesture', action });
    toast(action === 'shake' ? '已请求摇头' : '已请求点头');
  });
  let powerIntent = null;
  function openPowerDialog(action) {
    if (state.modelTask || servos.calibrating) return;
    if (!state.online || !state.foreground || state.powerBusy || updater?.applying) return;
    resetPads();
    powerIntent = { action, epoch: sessionEpoch, host: state.host };
    const label = action === 'reboot' ? '重启' : '关闭';
    $('powerDialogTitle').textContent = `${label}${state.name || '鸭子'}？`;
    $('powerDialogMessage').textContent = `请先扶稳鸭子。确认后将停止控制并${label}鸭子主板。` + (action === 'reboot' ? '重启完成后，请重新连接。' : '关机后需要手动重新开机。');
    $('confirmPower').textContent = `确认${label}`;
    $('powerDialog').showModal();
  }
  for (const [id, action] of [['rebootDuck', 'reboot'], ['shutdownDuck', 'shutdown'], ['quickShutdown', 'shutdown']]) $(id).onclick = () => openPowerDialog(action);
  $('checkPowerIdle').onclick = () => busy($('checkPowerIdle'), async () => {
    if (state.mode !== 'service' || !state.online || state.powerBusy || !state.foreground) return;
    if (!window.confirm('确认鸭子已停稳、卸力且没有正在关机或重启？核验通过后解除限制，仍保持卸力。')) return;
    const epoch = sessionEpoch;
    const result = await post('/api/system/power', { action: 'confirm_idle' });
    if (epoch !== sessionEpoch) return;
    if (!result.accepted || result.control?.power_pending !== null) throw new Error('尚未确认电源状态');
    state.powerMessage = '已确认没有待执行的电源操作。鸭子保持卸力。';
    await refreshStatus();
  });
  $('cancelPower').onclick = () => { if (!state.powerBusy) $('powerDialog').close(); };
  $('powerDialog').addEventListener('close', () => { if (!state.powerBusy) powerIntent = null; });
  $('powerDialog').addEventListener('cancel', event => { if (state.powerBusy) event.preventDefault(); });
  $('confirmPower').onclick = () => busy($('confirmPower'), async () => {
    const intent = powerIntent;
    if (!intent || state.powerBusy || state.modelTask) return;
    if (!state.foreground) throw new Error('请回到 APP 前台重新确认');
    if (!state.online || intent.epoch !== sessionEpoch || intent.host !== state.host) { $('powerDialog').close(); throw new Error('连接已变化，请重新确认电源操作'); }
    state.powerBusy = true;
    cancelStandUp('正在执行电源操作，已停止等待起身结果。');
    state.powerMessage = '正在提交电源操作，控制已暂停…';
    resetPads(); renderEnabled();
    let submitted = false;
    try {
      await servos.release();
      if (!state.online || intent.epoch !== sessionEpoch) throw new Error('连接已断开，尚未提交电源操作');
      submitted = true;
      const result = await post('/api/system/power', { action: intent.action });
      if (result.accepted !== true) throw new Error(result.reason || '板端未确认接受电源操作');
      state.powerMessage = intent.action === 'reboot'
        ? '板端已接受重启请求。等待鸭子启动后，请重新连接。'
        : '板端已接受关机请求。再次使用时，请手动开机并连接。';
    } catch (error) {
      state.powerMessage = submitted ? `未确认电源操作结果：${explain(error)}。请检查鸭子状态后重新连接；不会自动重试。` : explain(error);
      toast(state.powerMessage, true);
    } finally {
      // A missing reply may mean the board has already shut down. Never replay it.
      if (submitted) { await disconnectLan(); await native('disconnect').catch(() => {}); state.ble = false; }
      state.powerBusy = false; powerIntent = null; $('powerDialog').close();
      renderConnection(); renderStatus();
    }
  });
  let servoWasLocked = false;
  const servos = window.DuckServos.mount({
    container: $('servoGroups'), status: $('servoStatus'), exit: $('exitServos'), refresh: $('refreshServos'),
    calibrate: $('calibrateServos'), calibrationStatus: $('servoCalibrationStatus'),
    isSe9: () => Boolean(state.online && webBackend?.se9),
    rpc: (method, params, timeout) => rtc.rpc(method, params, timeout),
    guard: () => {
      if (state.modelTask) throw new Error('模型配置正在更新，请等待板端确认。');
      if (!state.online || !state.foreground || state.powerBusy || updater?.applying) throw new Error('请在前台连接鸭子，等待电源或升级操作结束后操作');
    },
    changed: () => {
      renderEnabled();
      if (servos.locked !== servoWasLocked) { servoWasLocked = servos.locked; renderActions(); }
      if (servos.locked) manual.suspend();
    },
    error: message => toast(message, true)
  });
  function espControlBusy() {
    return webBackend?.directJoystick && (webBackend.steeringEsp32 || manual.sent || manual.releasing
      || state.rearmPending || pausedStick || rtc.dc?.bufferedAmount > 0);
  }
  setInterval(() => {
    if (webBackend?.directJoystick && !servos.locked) {
      if (!state.foreground || document.hidden || espControlBusy() || state.statusPending || rtc.pending.size) return;
      const visible = id => {
        const rect = $(id).getBoundingClientRect();
        return rect.bottom > 0 && rect.top < window.innerHeight;
      };
      if (!(visible('servoGroups') && !visible('movePad')) && !visible('calibrateServos')) return;
    }
    servos.tick(webBackend?.steeringEsp32);
  }, 250);

  updater = new window.DuckUpdate.Controller({
    rpc: (method, params, timeout = 125000) => updater.transport === 'lan'
      ? rtc.rpc(method, params, timeout) : native('bleRpc', { method, params }, timeout),
    prepare: async () => {
      if (!state.foreground) throw new Error('请在 APP 前台安装更新');
      if (state.modelTask) throw new Error('模型配置正在更新，请等待板端确认。');
      if (servos.calibrating) throw new Error('请等待舵机校零结束');
      if (state.powerBusy) throw new Error('电源操作尚未完成');
      if (state.status?.voice?.enabled) throw new Error('请先关闭板载语音控制');
      cancelStandUp('正在准备升级，已停止等待起身结果。');
      resetPads(); await servos.release();
      await disconnectLan();
      // Let mediad observe the closed control session before updaterd's preflight.
      await new Promise(resolve => setTimeout(resolve, 1000));
    },
    changed: () => {
      if (!updater) return;
      $('updateInstalled').textContent = updater.installed || '—';
      $('updateHardware').textContent = window.DuckUpdate.hardwareText(updater.hardwareRevision);
      $('updateCandidate').textContent = updater.candidate || '—';
      $('updateNotes').textContent = updater.notes || '检查更新后显示版本说明。';
      $('updateState').textContent = updater.text;
      $('updateProgress').hidden = !updater.applying;
      if (updater.percent === null) $('updateProgress').removeAttribute('value');
      else $('updateProgress').value = updater.percent;
      renderEnabled();
    }
  });
  $('updateSource').textContent = `发布地址：${window.DuckUpdate.RELEASES_URL}`;
  $('checkUpdate').onclick = () => updater.check();
  $('installUpdate').onclick = () => {
    if (updater.busy) return;
    if (!updater.canInstall) {
      openDevices();
      checkAfterBle = true;
      $('deviceHelp').textContent = state.name
        ? `请选择 ${state.name} 的蓝牙。连接后会重新检查该鸭子的更新。`
        : '请选择要更新的鸭子。蓝牙连接后会检查更新。';
      if (!state.scanning) scan();
      return;
    }
    if (!updater.candidate) return;
    updateIntent = { version: updater.candidate, epoch: updater.epoch };
    $('updateConfirmText').textContent = `将 ${state.name || '当前鸭子'} 从 ${updater.installed || '未知版本'} 升级到 ${updateIntent.version}。请先放稳鸭子并停止运动。安装时会关闭当前遥控连接，完成后请重新连接。`;
    $('updateDialog').showModal();
  };
  $('cancelUpdate').onclick = () => { updateIntent = null; $('updateDialog').close(); };
  $('confirmUpdate').onclick = () => {
    const intent = updateIntent; updateIntent = null; $('updateDialog').close();
    if (intent && updater.valid(intent.epoch)) updater.apply(intent.version);
  };

  async function persistSettings() {
    try { await native('saveSettings', { value: state.settings }); }
    catch (error) { toast(`设置未保存：${explain(error)}`, true); }
  }
  function renderJoystickSpeed() {
    $('linearSpeed').value = state.settings.linearSpeed.toFixed(2);
    $('turnSpeed').value = state.settings.turnSpeed.toFixed(2);
    $('speedSummary').textContent = `速度上限：前进 / 横移 ${state.settings.linearSpeed.toFixed(2)} m/s · 转向 ${state.settings.turnSpeed.toFixed(2)} rad/s`;
    $('phoneLanguage').value = state.settings.voice.language;
    for (const [id, key] of voiceFields) $(id).value = String(state.settings.voice[key]);
  }
  const voiceFields = [['voiceDuration', 'maxDurationSeconds'], ['voiceSteps', 'maxSteps'], ['voiceDistance', 'maxDistanceMeters'],
    ['voiceForwardSpeed', 'distanceForwardSpeed'], ['voiceBackSpeed', 'distanceBackSpeed'], ['voiceDistanceTime', 'distanceSecondsPerMeter']];
  $('saveVoiceSettings').onclick = () => busy($('saveVoiceSettings'), async () => {
    if (!state.online || state.loginEpoch !== null) throw new Error('请先连接鸭子并等待设置读取完成');
    const voice = { ...state.settings.voice };
    for (const [id, key] of voiceFields) {
      if (!$(id).checkValidity() || !Number.isFinite($(id).valueAsNumber)) throw new Error('请按各字段标注范围填写有效语音参数');
      voice[key] = $(id).valueAsNumber;
    }
    resetPads(); state.settings = C.settings({ ...state.settings, voice });
    await native('saveSettings', { value: state.settings }); renderJoystickSpeed(); toast('语音参数已保存，旧移动已归零');
  });
  $('saveJoystickSpeed').onclick = () => busy($('saveJoystickSpeed'), async () => {
    if (!state.online || state.loginEpoch !== null) throw new Error('请先连接鸭子并等待设置读取完成');
    const linearSpeed = $('linearSpeed').valueAsNumber, turnSpeed = $('turnSpeed').valueAsNumber;
    if (!Number.isFinite(linearSpeed) || linearSpeed < 0.01 || linearSpeed > 0.3) throw new Error('前进 / 横移速度请输入 0.01–0.30 m/s');
    if (!Number.isFinite(turnSpeed) || turnSpeed < 0.01 || turnSpeed > 1.5) throw new Error('转向速度请输入 0.01–1.50 rad/s');
    if ($('linearSpeed').validity.stepMismatch || $('turnSpeed').validity.stepMismatch) throw new Error('速度最多保留两位小数');
    resetPads();
    state.settings = C.settings({ ...state.settings, linearSpeed, turnSpeed });
    renderJoystickSpeed();
    try { await native('saveSettings', { value: state.settings }); }
    catch (error) { throw new Error(`本次速度已调整，但保存失败：${explain(error)}`); }
    toast('速度已保存，重新推动摇杆生效');
  });
  function hasTimedMotion(action) {
    return state.online && state.mode === 'web' && Boolean(state.models.slots?.[action.slot]?.path);
  }
  function renderTimedMotion(robot) {
    const text = ({
      handstand_setup: '请在 5 秒内托稳鸭子并翻转至头朝下。',
      handstand: '倒立中，请保持支撑。',
      hop_stable: '跳跃中。',
      motion_hold: '动作已停，请托稳并扶正。'
    })[robot?.policy];
    const message = state.online && typeof text === 'string' ? text : '';
    const status = $('timedMotionStatus');
    status.hidden = !message;
    if (status.textContent !== message) status.textContent = message;
    $('stopTimedMotion').hidden = !message && !C.ACTIONS.some(action => action.webMotion && hasTimedMotion(action));
  }
  function renderActions() {
    if (state.online && webBackend?.se9) {
      $('actionGrid').replaceChildren(); $('actionPagination').replaceChildren();
      return;
    }
    const actions = state.settings.actionOrder
      .filter(id => !state.settings.hiddenActions.includes(id))
      .map(id => C.ACTIONS.find(a => a.id === id))
      .filter(action => !action.webMotion || hasTimedMotion(action));
    const pages = Math.max(1, Math.ceil(actions.length / state.settings.actionsPerPage));
    state.actionPage = Math.min(state.actionPage, pages - 1);
    const list = $('actionGrid'); list.replaceChildren();
    if (!actions.length) empty(list, '还没有显示的动作，请到设置中编排。');
    for (const action of actions.slice(state.actionPage * state.settings.actionsPerPage, (state.actionPage + 1) * state.settings.actionsPerPage)) {
      const slot = state.models.slots && state.models.slots[action.slot];
      const available = Boolean(slot && (slot.id || slot.path));
      const item = button(list, '', 'action-button', async () => {
        resetPads();
        const result = await post('/api/control', { kind: 'action', action: action.id });
        if (result.motion?.accepted === true) toast(`已请求${action.name}。`);
        await refreshStatus();
      });
      const icon = document.createElement('span'); icon.className = 'action-icon'; icon.textContent = action.icon;
      const label = document.createElement('span');
      const title = document.createElement('strong'); title.textContent = action.name;
      const subtitle = document.createElement('small'); subtitle.textContent = state.online ? available ? action.hint || '点击运行' : '未配置模型' : '连接后可用';
      label.append(title, subtitle); item.append(icon, label); item.disabled = !state.online || !available || servos.locked || state.powerBusy || Boolean(standUpTask) || Boolean(state.modelTask);
    }
    const pagination = $('actionPagination'); pagination.replaceChildren();
    for (let page = 0; page < pages; page++) {
      const index = page;
      button(pagination, String(page + 1), page === state.actionPage ? 'active' : '', async () => { state.actionPage = index; renderActions(); });
    }
  }
  function renderLayout() {
    const list = $('layoutList'); list.replaceChildren();
    $('actionsPerPage').value = String(state.settings.actionsPerPage);
    state.settings.actionOrder.forEach((id, index) => {
      const action = C.ACTIONS.find(item => item.id === id);
      const row = infoRow(list, action.name, C.SLOTS[action.slot] || '板载动作');
      const tools = document.createElement('div'); tools.className = 'layout-tools'; row.append(tools);
      for (const [label, delta] of [['↑', -1], ['↓', 1]]) {
        const item = button(tools, label, '', async () => {
          const order = state.settings.actionOrder;
          [order[index], order[index + delta]] = [order[index + delta], order[index]];
          renderLayout(); renderActions(); await persistSettings();
        });
        item.setAttribute('aria-label', `${action.name}${delta < 0 ? '上移' : '下移'}`);
        item.disabled = index + delta < 0 || index + delta >= state.settings.actionOrder.length;
      }
      const toggle = document.createElement('input'); toggle.type = 'checkbox'; toggle.checked = !state.settings.hiddenActions.includes(id);
      toggle.setAttribute('aria-label', `显示${action.name}`);
      toggle.onchange = () => {
        state.settings.hiddenActions = toggle.checked ? state.settings.hiddenActions.filter(item => item !== id) : [...state.settings.hiddenActions, id];
        state.actionPage = 0; renderActions(); persistSettings();
      };
      tools.append(toggle);
    });
  }
  $('actionsPerPage').onchange = () => {
    state.settings.actionsPerPage = Number($('actionsPerPage').value); state.actionPage = 0;
    renderActions(); persistSettings();
  };
  for (const [slot, name] of Object.entries(C.SLOTS)) {
    const option = document.createElement('option'); option.value = slot; option.textContent = name;
    $('modelSlot').append(option);
  }
  function bytes(value) { return Number.isFinite(value) ? value >= 1048576 ? `${(value / 1048576).toFixed(1)} MB` : `${Math.round(value / 1024)} KB` : '大小未知'; }
  function modelWritePin() {
    const pin = $('modelPin').value.trim();
    if (pin && !isPin(pin)) throw new Error('模型写入 PIN 必须为 6 位数字。');
    return pin || '000000';
  }
  function modelLibraryBusy() {
    return state.libraryTask?.epoch === sessionEpoch;
  }
  async function readModels() {
    const epoch = sessionEpoch, models = await request('GET', '/api/models');
    if (epoch !== sessionEpoch || !state.online) return;
    state.models = models; renderModels(); renderActions(); renderStatus(); renderEnabled();
  }
  async function libraryOperation(operation) {
    if (modelLibraryBusy()) return;
    const task = state.libraryTask = { epoch: sessionEpoch };
    renderEnabled();
    try { await operation(); }
    finally {
      if (state.libraryTask === task) {
        state.libraryTask = null;
        renderEnabled();
      }
    }
  }
  async function refreshModels() {
    await libraryOperation(readModels);
  }
  async function applyModel(model, importing = false) {
    if (state.modelTask || modelLibraryBusy()) return;
    if (!state.online || !state.foreground || state.loginEpoch !== null || state.driveModeTask || state.powerBusy || updater?.applying || servos.calibrating)
      throw new Error('请等待当前操作结束后再更新模型配置。');
    if (state.mode === 'web') modelWritePin();
    const epoch = sessionEpoch, task = state.modelTask = { host: state.host };
    const current = () => state.modelTask === task && sessionEpoch === epoch && state.online;
    let message = '', failed = false;
    try {
      cancelStandUp('模型更新已接管，正在自动卸力。');
      manual.suspend(); resetPads(); webBackend?.clearSkill(); webBackend?.cancelMouth(); webBackend?.cancelPendingAudio();
      renderEnabled(); renderActions();
      if (model) $('modelSlot').value = model.slot;
      renderModelFiles();
      $('modelResult').textContent = importing ? '选择模型后将自动应用，请托稳鸭子。' : model ? `正在应用 ${model.name}，请托稳鸭子。` : '正在回滚上次模型配置，请托稳鸭子。';
      if (servos.locked) await servos.release();
      if (manual.pending) await manual.pending.catch(() => {});
      while (manual.releasing && current()) await new Promise(resolve => setTimeout(resolve, 20));
      if (!current() || !state.foreground) return;
      let result;
      if (importing) {
        const slot = $('modelSlot').value;
        cancelPhoneInput('正在更新模型，手机语音已取消。');
        result = await native('pickUpload', { kind: 'model', slot, training: state.models.training,
          ...(state.mode === 'web' ? { modelPin: modelWritePin() } : {}) });
        if (!current()) return;
        // Older boards only stage uploads. Do not send a second apply on newer boards.
        if (!result?.slot && result?.item?.id) {
          await readModels();
          if (!current() || !state.foreground) return;
          const item = state.models.items?.find(entry => entry.id === result.item.id && entry.slot === slot);
          if (!item) throw new Error('文件已上传，暂时无法确认配置，请刷新模型库。');
          if (!item.in_use) result = await post('/api/models/apply', { slot, id: item.id });
        } else if (!result?.slot) {
          throw new Error('请刷新模型库确认上传结果。');
        }
      } else {
        result = await post('/api/models/apply', model ? { slot: model.slot, id: model.id } : { rollback: true });
      }
      if (current() && result.slot) $('modelSlot').value = result.slot;
      message = result.message || (model || importing ? '已应用模型。' : '已回滚模型配置。');
    } catch (error) {
      failed = true; message = explain(error);
    } finally {
      if (current()) {
        try {
          await refreshModels();
          if (state.mode === 'web' && !webBackend?.capabilities.modelsManage) message += ` ${state.models.reason || '无法刷新模型库。'}`;
          await refreshStatus();
        }
        catch { if (!failed) message += ' 请稍后刷新查看运行状态。'; }
        if (current()) {
          $('modelResult').textContent = message;
          if (message) toast(message, failed);
        }
      }
      if (state.modelTask === task) {
        state.modelTask = null;
        renderEnabled(); renderActions(); drawPads();
      }
    }
  }
  function renderModelFiles() {
    const slot = $('modelSlot').value, binding = state.models.slots?.[slot];
    function filename(path) {
      if (typeof path !== 'string' || path.trim().toLowerCase() === 'none') return '';
      const name = path.split(/[\\/]/).pop();
      const legacy = /^([a-f0-9]{24})\.onnx$/i.exec(name);
      return legacy ? state.models.items?.find(item => item.id === legacy[1])?.name || '旧模型未记录原文件名' : name;
    }
    $('configuredModelFile').textContent = !state.online ? '连接后读取' : binding?.filename || filename(binding?.path) || (binding ? '未配置' : '尚未读取');
    const loaded = state.models.loaded, mode = state.status?.mode;
    const otherMode = (slot === 'roller' && state.models.loaded_mode === 'walk') || (slot === 'walk' && state.models.loaded_mode === 'roller');
    $('loadedModelFile').textContent = !state.online ? '连接后读取' : !loaded || mode?.switching
      || (mode?.mode && state.models.loaded_mode && mode.mode !== state.models.loaded_mode) ? '尚未确认'
      : filename(loaded[slot]) || (otherMode && binding?.path ? `切换到${C.SLOTS[slot]}模式时加载` : '当前模式未加载');
  }
  $('modelSlot').onchange = renderModelFiles;
  function renderModels() {
    const list = $('modelList'); list.replaceChildren();
    const roller = $('modelSlot').querySelector('option[value="roller"]');
    const hasRoller = Object.prototype.hasOwnProperty.call(state.models.slots || {}, 'roller');
    roller.hidden = roller.disabled = !hasRoller;
    if (!hasRoller && $('modelSlot').value === 'roller') $('modelSlot').value = 'walk';
    renderModelFiles();
    const contract = state.models.training_details;
    $('trainingInfo').textContent = contract?.obs && contract?.actions ? `模型尺寸 · ${contract.obs} 维输入 / ${contract.actions} 维输出` : '';
    const recovering = Boolean(state.models.recovery);
    for (const note of [state.models.recovery, state.models.index_notice]) {
      if (note) $('trainingInfo').textContent += ' · ' + note;
    }
    if (!(state.models.items || []).length) empty(list, state.mode === 'web' && !webBackend?.capabilities.modelsManage
      ? '可继续使用鸭子已配置的动作。' : '模型库为空，请选择文件。');
    for (const model of state.models.items || []) {
      const row = infoRow(list, model.name || '未记录文件名', `${C.SLOTS[model.slot] || model.slot} · ${bytes(model.bytes)}${model.in_use ? (recovering ? ' · 已配置' : ' · 已应用') : ''}`);
      const useOriginalName = model.in_use && model.needs_named_path === true;
      const label = useOriginalName ? '使用原文件名' : !model.in_use ? '应用' : recovering ? '重新应用' : '已应用';
      const apply = button(row, label, '', () => applyModel(model));
      apply.dataset.protected = String(Boolean(model.in_use && !useOriginalName && !recovering));
      const remove = button(row, '删除', 'destructive', async () => {
        if (!window.confirm(`删除模型「${model.name || '未记录文件名'}」？`)) return;
        await libraryOperation(async () => {
          await request('DELETE', `/api/models/${encodeURIComponent(model.id)}`); await readModels();
        });
      }); remove.dataset.protected = String(Boolean(model.in_use || model.rollback_protected));
    }
  }
  $('refreshModels').onclick = () => busy($('refreshModels'), refreshModels);
  $('uploadModel').onclick = () => busy($('uploadModel'), () => applyModel(null, true));
  $('rollbackModel').onclick = () => busy($('rollbackModel'), () => applyModel(null));

  const audioNames = { alarm: '警报', greet: '打招呼', inquire: '好奇', peck: '啄啄', chirp: '啾啾', coo: '咕咕', laugh: '笑声', wheee: '欢呼' };
  async function refreshAudio() { state.audio = await request('GET', '/api/audio'); if (state.status) state.status.audio = state.audio; renderAudio(); renderEnabled(); }
  async function uploadAudio(target = {}) {
    if (audioUploadTask || !state.online || state.audio.uploads !== true) return;
    const name = target.tag ? audioNames[target.tag] || target.tag : target.replace_id ? (state.audio.items || []).find(item => item.id === target.replace_id)?.name : '';
    if ((target.tag || target.replace_id) && !window.confirm(`选择手机音频替换「${name}」？确认上传成功后生效，取消选择不会改变原音频。`)) return;
    const task = audioUploadTask = { epoch: sessionEpoch };
    renderEnabled();
    try {
      await native('pickUpload', { kind: 'audio', ...target });
      if (task.epoch !== sessionEpoch || !state.online) return;
      await refreshAudio();
      toast(name ? `「${name}」音频已替换` : '语音已导入');
    } catch (error) {
      if (task.epoch === sessionEpoch && state.online) throw error;
    } finally {
      if (audioUploadTask === task) audioUploadTask = null;
      renderAudio(); renderEnabled();
    }
  }
  function renderAudio() {
    const builtins = $('builtinAudio'); builtins.replaceChildren();
    for (const tag of state.audio.tags || []) {
      const entry = document.createElement('div'); entry.className = 'sound-entry'; entry.dataset.tag = tag; builtins.appendChild(entry);
      const override = state.audio.overrides?.[tag];
      const item = button(entry, audioNames[tag] || tag, 'audio-play', async () => {
        await post('/api/audio/play', { tag, mouth: $('audioMouth').checked });
        if (state.mode === 'web') state.webSoundPlayed = !(webBackend && webBackend.capabilities.audioStop);
        await refreshAudio();
      }); item.disabled = !state.online || state.powerBusy || servos.locked || Boolean(standUpTask) || (state.mode === 'web' && (!(webBackend && webBackend.capabilities.audioPlayback) || voiceBlocksManual()));
      const current = document.createElement('small'); current.textContent = override ? `自定义：${override.name}` : '内置声音'; entry.appendChild(current);
      button(entry, '替换', 'audio-manage', () => uploadAudio({ tag })).dataset.builtin = 'true';
      if (override) button(entry, '恢复内置', 'audio-manage audio-restore', async () => {
        if (!window.confirm(`恢复「${audioNames[tag] || tag}」的内置声音？当前自定义音频「${override.name}」将被移除。`)) return;
        await request('DELETE', `/api/audio/overrides/${tag}`); await refreshAudio(); toast('已恢复内置声音');
      }).dataset.builtin = 'true';
    }
    const list = $('audioList'); list.replaceChildren();
    if (!(state.audio.items || []).length) empty(list, !state.online ? '连接后读取语音库' : '还没有导入的语音');
    for (const audio of state.audio.items || []) {
      const row = infoRow(list, audio.name, `${Number.isFinite(audio.duration_s) ? `${audio.duration_s.toFixed(1)} 秒 · ` : ''}${bytes(audio.bytes)}`);
      row.classList.add('audio-file'); row.dataset.audioId = audio.id;
      const tools = document.createElement('div'); tools.className = 'audio-file-tools'; row.appendChild(tools);
      const play = button(tools, '播放', 'audio-file-play', async () => { await post('/api/audio/play', { id: audio.id, mouth: $('audioMouth').checked }); await refreshAudio(); });
      play.disabled = !state.online || state.powerBusy || servos.locked || Boolean(standUpTask) || (state.mode === 'web' && (!webBackend?.capabilities.audioFiles || voiceBlocksManual()));
      button(tools, '替换', 'audio-manage', () => uploadAudio({ replace_id: audio.id }));
      const remove = button(tools, '删除', 'destructive audio-manage', async () => {
        if (!window.confirm(`删除语音「${audio.name}」？`)) return;
        await request('DELETE', `/api/audio/${encodeURIComponent(audio.id)}`); await refreshAudio();
      }); remove.disabled = !state.online || state.powerBusy;
    }
    $('audioPlaying').textContent = audioDescription(state.audio);
  }
  function audioDescription(audio) {
    return audio.error || (audio.playback_state === 'unknown' ? audio.reason : audio.playing
      ? `${audio.playback_state === 'queued' ? '准备播放' : '正在播放'}：${audio.playing.name || audioNames[audio.playing.tag] || audio.playing.tag || '语音'}${audio.mouth ? ' · 嘴巴联动' : ''}` : '当前没有播放声音');
  }
  $('uploadAudio').onclick = () => busy($('uploadAudio'), () => uploadAudio());
  $('audioMouth').onchange = () => { state.preferAudioMouth = $('audioMouth').checked; renderEnabled(); };
  $('refreshAudioLibrary').onclick = () => busy($('refreshAudioLibrary'), refreshAudio);
  $('stopAudio').onclick = () => busy($('stopAudio'), async () => { await post('/api/audio/stop', {}); await refreshAudio(); });
  async function setBoardVoice(enabled) {
    if (enabled && state.mode === 'web' && state.webSoundPlayed) {
      if (!window.confirm('请确认鸭子的声音已播放完毕，再开启语音识别。')) { renderStatus(); return; }
      state.webSoundPlayed = false;
    }
    resetPads();
    try { await post('/api/voice', { enabled }); await refreshStatus(); }
    finally { renderStatus(); }
  }
  $('voiceToggle').onchange = () => busy($('voiceToggle'), () => setBoardVoice($('voiceToggle').checked));
  async function refreshDetection() {
    const result = await request('GET', '/api/detection');
    const value = result.detection || result;
    $('detectionToggle').checked = Boolean(value.enabled);
    $('detectionStatus').textContent = value.reason || (value.enabled ? `只读检测已开启${value.hz ? ` · ${value.hz} Hz` : ''}，不驱动舵机。` : '只读检测已关闭，不驱动舵机。');
    renderEnabled();
  }
  async function setDetection(enabled) {
    const epoch = sessionEpoch;
    try { await post('/api/detection', { enabled }); await refreshDetection(); }
    catch (error) { await refreshDetection().catch(() => {}); throw error; }
    if (epoch !== sessionEpoch || !state.online || !state.foreground) return;
    if (state.mode === 'service') rtc.connect(state.host, state.signallingPort);
    toast('检测配置已更新');
  }
  $('detectionToggle').onchange = () => busy($('detectionToggle'), () => setDetection($('detectionToggle').checked));
  let detectionTimer;
  function clearDetections() { $('detectionBoxes').replaceChildren(); $('detectionCount').textContent = '检测 —'; }
  function renderDetections(value) {
    clearTimeout(detectionTimer); detectionTimer = setTimeout(clearDetections, 2500);
    if (!value || !Number.isFinite(value.width) || !Number.isFinite(value.height)) return;
    const svg = $('detectionBoxes'); svg.setAttribute('viewBox', `0 0 ${value.width} ${value.height}`); svg.replaceChildren();
    for (const box of value.boxes || []) {
      if (![box.x0, box.y0, box.x1, box.y1].every(Number.isFinite)) continue;
      const rect = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
      for (const [key, value] of Object.entries({ x: box.x0, y: box.y0, width: Math.max(0, box.x1 - box.x0), height: Math.max(0, box.y1 - box.y0) })) rect.setAttribute(key, String(value));
      svg.append(rect);
    }
    $('detectionCount').textContent = `${(value.boxes || []).length} 只鸭子${Number.isFinite(value.took_ms) ? ` · ${Math.round(value.took_ms)} ms` : ''}`;
  }
  function cameraState(message) {
    const previewMessage = state.camera ? message : '预览未开启';
    $('cameraState').textContent = previewMessage; $('cameraCaption').textContent = previewMessage;
    $('cameraToggle').textContent = state.camera ? '关闭预览' : '开启预览';
    $('cameraDot').className = 'dot' + (state.camera && message === '视频已连接' ? ' online' : '');
    if (!state.camera || message !== '视频已连接') { $('cameraPlaceholder').hidden = false; clearDetections(); }
  }
  function videoInfo(value) {
    if (!value) return;
    const rotation = ((Number(value.rotate) || 0) % 360 + 360) % 360;
    state.cameraRotation = rotation;
    $('cameraVideo').className = rotation ? `turn${rotation}` : '';
    const quarter = rotation === 90 || rotation === 270;
    const width = quarter ? value.height : value.width; const height = quarter ? value.width : value.height;
    if (width > 0 && height > 0) $('videoBox').style.aspectRatio = `${width} / ${height}`;
  }
  const rtc = new C.DuckRTC({
    controlReady: () => { syncChat(); if (state.online && !servos.connected) servos.connect(webBackend?.directJoystick); },
    state: message => {
      cameraState(message);
      syncChat();
      if (message === '视频已连接') {
        if (webReconnect?.rtcOnly && !webReconnect.inFlight && rtc.isOpen()) cancelWebReconnect(false);
        if (state.online && rtc.isOpen() && !servos.connected) servos.connect(webBackend?.directJoystick);
      }
      if (/断开|失败|结束/.test(message) && state.online && state.loginEpoch === null) {
        resetPads();
        cancelStandUp('控制通道已断开，起身结果未确认；重新连接后请检查鸭子状态。');
        servos.disconnect();
        if (state.powerBusy) return;
        beginWebReconnect(new Error(message), state.mode === 'service');
      }
    },
    error: error => { cameraState('视频服务发生错误'); toast(`视频：${explain(error)}`, true); },
    track: stream => {
      $('cameraVideo').srcObject = stream;
      if (state.camera) $('cameraVideo').play().catch(() => {});
      else $('cameraVideo').pause();
      $('cameraVideo').onloadeddata = () => {
        if (state.camera) { $('cameraPlaceholder').hidden = true; cameraState('视频已连接'); }
      };
    },
    notification: (method, params) => {
      if (method === 'media.video') videoInfo(params);
      else if (method === 'media.detections' && state.camera) renderDetections(params);
      else if (method === 'robot.state') { servos.observe(params); observeStandUp(params); observeMouth(params); renderTimedMotion(params); }
    }
  });
  function setCamera(enabled) {
    if (!state.online) return;
    state.camera = enabled;
    if (state.camera) {
      if (!rtc.ws || rtc.ws.readyState >= 2) rtc.connect(state.host, state.signallingPort);
      else {
        cameraState($('cameraVideo').srcObject ? '视频已连接' : '正在连接相机');
        if (rtc.isOpen()) rtc.rpc('media.video').then(videoInfo).catch(error => toast(explain(error), true));
        $('cameraVideo').play().then(() => { if ($('cameraVideo').readyState >= 2) $('cameraPlaceholder').hidden = true; }).catch(() => {});
      }
    } else { $('cameraVideo').pause(); cameraState('预览未开启'); }
    $('cameraToggle').textContent = state.camera ? '关闭预览' : '开启预览';
  }
  $('cameraToggle').onclick = () => setCamera(!state.camera);

  function number(value, digits = 0, unit = '') { return Number.isFinite(value) ? `${value.toFixed(digits)}${unit}` : '—'; }
  function observeMouth(robot) {
    if (robot && Number.isFinite(robot.t) && robot.t !== state.mouthTime) {
      state.mouthTime = robot.t; state.mouthAngle = webBackend?.se9 ? robot.mouth_rad : robot.joints && robot.joints[9]; state.mouthAt = Date.now();
    }
    renderMouth();
  }
  function renderMouth() {
    const angle = state.online && Date.now() - state.mouthAt < 2500 && Number.isFinite(state.mouthAngle) ? state.mouthAngle * 180 / Math.PI : null;
    $('mouthReading').textContent = `实时角度 ${number(angle, 1, '°')}`;
  }
  setInterval(renderMouth, 500);
  function modelCount() { return Object.values(state.models.slots || {}).filter(slot => slot && (slot.path || slot.id)).length; }
  function renderStatus() {
    renderModelFiles();
    renderMouth();
    const status = state.status;
    const mode = state.online && status && !status.telemetry_stale ? status.mode?.mode : null;
    $('driveModeCurrent').textContent = mode === 'roller' ? '当前：轮滑（rollers）' : mode === 'walk' ? '当前：行走' : '当前模式：待读取';
    const stale = Boolean(status && status.telemetry_stale);
    const health = !stale && status && status.health || {};
    const robot = status && status.state || {};
    renderTimedMotion(stale ? null : robot);
    const battery = health.battery || {};
    const batteryPercent = number(battery.percent, 0, '%'); const boardTemp = number(health.cpu_temp_c, 0, '°C');
    $('miniBattery').textContent = batteryPercent; $('systemBattery').textContent = batteryPercent;
    $('miniTemp').textContent = boardTemp;
    const power = C.powerLabels(state.online ? health : null);
    $('systemPowerSource').textContent = power.source;
    $('systemPowerBoard').textContent = power.status;
    $('systemVoltage').textContent = Number.isFinite(battery.volts) ? `${battery.volts.toFixed(2)} V` : '尚未读取';
    $('systemCpuTemp').textContent = number(health.cpu_temp_c, 0, '°C');
    $('miniModels').textContent = state.online ? String(modelCount()) : '—';
    $('systemModelCount').textContent = state.online ? String(modelCount()) : '—';
    $('modelLibraryCount').textContent = state.online && (state.mode === 'service' || webBackend?.capabilities.modelsManage) ? `库中 ${(state.models.items || []).length} 个模型` : '已配置到动作槽';
    const policy = stale ? '遥测中断' : C.policyLabel(robot, health);
    $('policyBadge').textContent = state.online ? policy : '未连接';
    $('policyBadge').className = 'badge' + (state.online ? ' good' : '');
    $('systemPolicy').textContent = state.online ? policy : '—';
    $('healthBadge').textContent = !state.online ? '暂无控制状态' : stale ? '控制状态已过期' : health.healthy ? '控制循环正常' : health.degraded ? '控制状态降级' : health.reason ? '需要检查' : '等待控制状态';
    $('healthBadge').className = 'badge' + (state.online && health.healthy ? ' good' : state.online ? ' warn' : '');
    $('healthReason').textContent = status && status.error || health.reason || (stale ? '鸭子实时遥测已中断，电量和温度暂不显示。' : '电量和温度来自鸭子实时回报；未知时显示 —。');
    const voice = status && status.voice || {};
    const control = status && status.control || {};
    $('motionHint').textContent = webBackend?.se9 ? 'SE 九轴仅支持轮滑。先起身站稳，再推杆。松杆停滑，停止会让头嘴回位。' : state.mode === 'service'
      ? '摇杆优先，松开立即归零。语音保持监听；停止指令优先，回中后再推可恢复控制。'
      : '松开摇杆立即归零。当前网页协议不支持语音与摇杆同时仲裁；手动遥控前请关闭语音控制。';
    if (voiceBlocksManual()) { if (manual.sent || !centered()) resetPads(); manual.suspend(); }
    $('voiceToggle').checked = Boolean(voice.enabled);
    $('voiceStatus').textContent = !state.online ? '未连接' : voice.reason || voice.status || (voice.running ? '语音控制正在运行' : voice.paused_for_audio ? '播放语音中，识别暂时停用' : voice.enabled ? '语音控制启动中' : '语音控制已关闭');
    $('systemVoice').textContent = state.online ? voice.running ? '运行中' : voice.enabled ? '启动中' : '已关闭' : '—';
    $('systemControl').textContent = !state.online ? '—' : control.maintenance ? '维护操作中' : control.manual_active ? '手动控制中' : control.stop_latched ? '已停止' : '待命';
    $('simulationNotice').hidden = !(status && status.simulated);
    if (status && status.audio) {
      const audio = status.audio;
      $('audioPlaying').textContent = voiceBlocksManual() ? '网页模式播放前请先关闭语音控制，避免声音被识别为指令。' : audioDescription(audio);
      if (state.mode === 'web') document.querySelectorAll('#builtinAudio .audio-play, #audioList .audio-file-play').forEach(item => { item.disabled = !state.online || state.powerBusy || servos.locked || Boolean(standUpTask) || voiceBlocksManual() || !webBackend || !webBackend.capabilities.audioPlayback || (item.classList.contains('audio-file-play') && !webBackend.capabilities.audioFiles); });
    }
  }
  async function refreshStatus(periodic = false, initialized = null) {
    if (periodic && webBackend?.directJoystick && !state.foreground) return;
    if (state.statusPending) return state.statusPending;
    const epoch = sessionEpoch; const controlAtStart = controlEpoch;
    const task = (async () => {
      const result = initialized || (periodic && webBackend?.directJoystick
        ? await webBackend.refreshStatus(true) : await request('GET', '/api/status'));
      if (epoch !== sessionEpoch) return;
      state.status = result; state.lastStatusAt = Date.now();
      if (webBackend?.directJoystick) diagnostics.observeHealth(result.health);
      servos.observe(result.state);
      observeStandUp(result.state);
      observeMouth(result.state);
      if (result.audio) state.audio = result.audio;
      if (controlAtStart === controlEpoch) acceptControl(result.control);
      state.name = result.name || state.name; state.serial = result.serial || state.serial;
      if (result.network) setDuckNetwork(result.network, state.mode === 'web' ? '网页' : '扩展服务');
      if (result.models) state.models = { ...state.models, ...result.models };
      renderConnection(); renderStatus();
      if (periodic && webBackend?.directJoystick && state.foreground && !document.hidden && !espControlBusy()
          && !rtc.pending.size && (result.audio?.playing || ['playing', 'queued'].includes(result.audio?.playback_state))) {
        webBackend.refreshAudio().then(audio => {
          if (epoch !== sessionEpoch || state.status !== result) return;
          state.audio = result.audio = audio; renderAudio(); renderEnabled();
        }).catch(() => {});
      }
    })();
    state.statusPending = task;
    try { return await task; }
    finally { if (state.statusPending === task) state.statusPending = null; }
  }
  $('refreshSystem').onclick = () => busy($('refreshSystem'), refreshStatus);
  setInterval(() => {
    diagnostics.paint();
    if (!state.foreground || document.hidden || !state.networkBinding) return;
    if (webBackend?.directJoystick && (espControlBusy() ||
        (diagnostics.media && Array.isArray(state.status?.health?.diagnostics)))) return;
    diagnostics.poll();
  }, 2000);
  setInterval(() => {
    renderWifiSignal();
    if (!state.online || state.powerBusy || state.modelTask || document.hidden) return;
    const epoch = sessionEpoch;
    refreshStatus(true).catch(error => {
      if (epoch !== sessionEpoch || !state.online || state.powerBusy || state.modelTask || state.loginEpoch !== null) return;
      if (Date.now() - state.lastStatusAt > 6500) {
        beginWebReconnect(error);
        cameraState('设备连接已中断'); toast(`连接中断：${explain(error)}`, true);
      }
    });
  }, 2000);
  async function start() {
    diagnostics.paint();
    renderConnection(); renderLayout(); renderActions(); renderAudio(); renderStatus(); renderJoystickSpeed();
    if (!window.DuckNative) {
      $('scanStatus').textContent = '离线界面预览';
      empty($('deviceList'), '可浏览界面；真实蓝牙与控制功能需安装安卓 APK。');
      return;
    }
    try {
      state.settings = C.settings(await native('loadSettings', {}, 10000));
      resetPads(); renderJoystickSpeed();
      $('hostInput').value = state.settings.host;
      $('connectionMode').value = state.settings.connectionMode;
      $('connectionMode').onchange();
      renderLayout(); renderActions();
      const info = await native('appInfo', {}, 10000);
      $('appVersion').textContent = info.version || info.versionName || 'Android';
    } catch (error) { toast(explain(error), true); }
    openDevices();
  }
  start();
})();
