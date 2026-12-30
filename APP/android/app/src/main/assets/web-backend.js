(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.DuckWebBackend = api.DuckWebBackend;
})(typeof globalThis === 'object' ? globalThis : this, function () {
  'use strict';
  const SLOTS = ['walk', 'stand', 'sitstand', 'ground_pick', 'kick_left', 'kick_right', 'roulade'];
  const ACTIONS = ['ground_pick', 'kick_left', 'kick_right', 'sit_toggle', 'roulade'];
  const TIMED_SKILLS = ['handstand', 'hop_stable'];
  const UPRIGHT_POLICIES = ['stand', 'walk'];
  const NEUTRAL_MOVE = { vx: 0, vy: 0, vyaw: 0 };
  const JOYSTICK_GAP_MS = 500;
  const TAGS = ['alarm', 'greet', 'inquire', 'peck', 'chirp', 'coo', 'laugh', 'wheee'];
  const HEAD = ['neck_pitch', 'head_pitch', 'head_yaw', 'head_roll'];
  const UNSUPPORTED = {
    models: '当前鸭子软件不支持 8080 模型管理，请更新鸭子软件，或连接已安装的 8081 扩展服务。',
    files: '当前板端不支持自定义音频库，请更新板端 mediad 和 robotd 后重试',
    audioStop: '当前板端尚未提供受管理音频停止接口，请安装新版板端运行时',
    mouthAudio: '当前板端尚未提供声音与嘴部联动，请安装新版板端运行时',
    audioVoice: '当前网页接口无法在播放时自动暂停识别，请先关闭语音控制或连接扩展服务',
    detection: '当前网页接口没有只读检测开关；已有相机检测框可查看，视觉功能仍由板端报告',
    voiceManual: '当前网页接口不支持语音与摇杆同时仲裁，请先关闭语音控制或连接扩展服务'
  };

  function unsupported(message) { const error = new Error(message); error.code = 'UNSUPPORTED'; throw error; }
  function requireValue(condition, message) { if (!condition) throw new Error(message); }
  function finite(value, lo, hi, name) {
    requireValue(typeof value === 'number' && Number.isFinite(value) && value >= lo && value <= hi, `${name}超出有效范围`);
    return value;
  }
  function manualVelocity({ vx = 0, vy = 0, vyaw = 0 }) {
    return [finite(vx, -.4, .4, '前后速度'), finite(vy, -.3, .3, '横向速度'), finite(vyaw, -1.5, 1.5, '转向速度')];
  }
  function documentHidden() { return typeof document !== 'undefined' && document.hidden; }
  function modelPath(value) {
    return typeof value === 'string' && value.trim() && value.trim().toLowerCase() !== 'none' ? value : null;
  }

  class DuckWebBackend {
    constructor(rtc, audioLibraryRequest = null, modelLibraryRequest = null) {
      this.rtc = rtc;
      this.audioLibraryRequest = audioLibraryRequest;
      this.modelLibraryRequest = modelLibraryRequest;
      this.modelLibrary = null;
      this.modelLibraryReason = UNSUPPORTED.models;
      this.modelLibraryVersion = 0;
      this.modelLibraryRefresh = null;
      this.audioLibrary = { items: [], overrides: {}, uploads: false, library_reason: UNSUPPORTED.files };
      this.libraryVersion = 0;
      this.info = {}; this.health = {}; this.mode = {}; this.network = {}; this.models = {};
      this.state = {}; this.stateAt = 0; this.healthAt = 0; this.lastRobotTime = undefined;
      this.voice = { available: false, enabled: false, running: false, paused_for_audio: false, status: '未知', reason: '尚未读取板端语音状态' };
      this.vision = { available: false, enabled: false, state: 'unknown', reason: '尚未读取板端视觉状态' };
      this.capabilities = { voice: false, detection: false, audioPlayback: true, audioStop: false,
        uploads: false, modelsManage: false, mouthAudio: false, voiceManualArbitration: false, audioPausesVoice: false };
      this.controlState = { manual_active: false, stop_latched: false, velocity: [0, 0, 0], maintenance: false };
      this.manualUntil = 0;
      this.motionEpoch = 0;
      this.joystick = null;
      this.moveSequence = 0;
      this.lastMoveAck = 0;
      this.timedSkill = null;
      this.standUpVersion = 0; this.standUpActive = false;
      this.voiceVersion = 0;
      this.voiceKnown = false;
      this.voiceChanging = false;
      this.powerPending = false;
      this.audioState = null; this.audioVersion = 0; this.mouthVersion = 0;
      this.unsubscribe = typeof rtc.onNotification === 'function' ? rtc.onNotification((method, params) => this.notification(method, params)) : null;
    }

    async call(method, params = {}) {
      const value = await this.rtc.rpc(method, params);
      requireValue(value && typeof value === 'object' && !Array.isArray(value), `${method}未返回有效状态`);
      if (value.accepted === false) { const error = new Error(value.reason || '机器人拒绝了请求'); error.code = 'REFUSED'; throw error; }
      return value;
    }

    static async standUp(rpc, { current = () => true, progress = () => {}, submitted = () => {}, basicEnable = false } = {}) {
      const check = () => {
        if (!current()) { const error = new Error('起身操作已取消'); error.code = 'CANCELLED'; throw error; }
      };
      const call = async (method, params = {}) => {
        check();
        let result;
        try { result = await rpc(method, params); } catch (error) { check(); throw error; }
        check();
        requireValue(result && typeof result === 'object' && !Array.isArray(result), `${method}未返回有效状态`);
        if (result.accepted === false) { const error = new Error(result.reason || '板端拒绝起身请求'); error.code = 'REFUSED'; throw error; }
        return result;
      };
      check(); progress('正在检查机器人与 IMU 状态…');
      const health = await call('robot.health');
      requireValue(health.healthy === true && health.imu?.ready === true, health.reason || '机器人或 IMU 未就绪，请稍后重试');
      progress(basicEnable ? '正在检查运动策略…' : '正在检查起身模型…');
      const models = await call('robot.subscribe', { hz: 2 });
      // Upstream can use the walk policy at zero velocity without a separate stand model.
      const loaded = modelPath(models.stand) || (basicEnable && modelPath(models.walk));
      requireValue(!models.unavailable && loaded, models.unavailable || (basicEnable ? '板端未配置运动策略' : '板端未配置起身模型'));
      progress('正在停止当前动作…');
      await call('robot.stop');
      progress(basicEnable ? '正在启用运动策略…' : '正在提交起身请求…');
      check(); submitted();
      const params = basicEnable ? { on: true, toggle: false }
        : { on: true, toggle: false, stand_up: true, ignore_protection: true };
      let result;
      try { result = await call('robot.enable', params); }
      catch (error) {
        // Only an explicit parameter rejection proves that this attempt did not execute.
        if (basicEnable || error.code !== -32602 || !/\bunknown field\s+[`'"]?ignore_protection\b[`'"]?/i.test(error.message || '')) throw error;
        check(); progress('旧板端不支持 ignore_protection，正在使用兼容起身请求…');
        const { ignore_protection, ...compatible } = params;
        result = await call('robot.enable', compatible);
      }
      requireValue(result.accepted === true, '板端未确认接受起身请求，请检查状态后再操作');
      return result;
    }

    async standUp(options = {}) {
      requireValue(!this.powerPending, '电源操作已提交，控制已暂停');
      requireValue(!this.standUpActive, '起身请求正在处理，请勿重复点击');
      this.cancelManual(); this.stopSkill(); this.cancelMouth();
      const version = ++this.standUpVersion;
      this.standUpActive = true;
      try {
        return await DuckWebBackend.standUp(this.rtc.rpc.bind(this.rtc), { ...options, basicEnable: this.upstreamRust,
          current: () => version === this.standUpVersion && this.standUpActive && !this.powerPending && (!options.current || options.current()) });
      } finally { if (version === this.standUpVersion) this.standUpActive = false; }
    }

    static async setPosture(rtc, target, { current = () => true, progress = () => {}, afterTime, basicEnable = false } = {}) {
      requireValue(['stand', 'sit'].includes(target), '目标姿态无效');
      requireValue(typeof rtc.onNotification === 'function', '无法读取实时姿态，未发送切换指令');
      let frame = null, frameAt = 0, lastTime = Number.isFinite(afterTime) ? afterTime : -Infinity;
      let standupSince = Infinity, sawStandUp = false;
      const check = () => {
        if (!current() || !rtc.isOpen()) { const error = new Error('姿态操作已取消'); error.code = 'CANCELLED'; throw error; }
      };
      const call = async (method, params = {}) => {
        check(); const result = await rtc.rpc(method, params); check();
        requireValue(result && typeof result === 'object' && !Array.isArray(result), `${method}未返回有效状态`);
        if (result.accepted === false) { const error = new Error(result.reason || '板端拒绝姿态请求'); error.code = 'REFUSED'; throw error; }
        return result;
      };
      const unsubscribe = rtc.onNotification((method, value) => {
        if (method === 'robot.state' && value && Number.isFinite(value.t) && value.t > lastTime) {
          frame = value; lastTime = value.t; frameAt = Date.now();
          if (value.t > standupSince && value.policy === 'standup') sawStandUp = true;
        }
      });
      const waitFrame = async (predicate, since, timeout, message) => {
        const until = Date.now() + timeout;
        do {
          check();
          if (frame && frame.t > since && Date.now() - frameAt <= 2500 && predicate(frame)) return frame;
          await new Promise(resolve => setTimeout(resolve, 25));
        } while (Date.now() < until);
        throw new Error(message);
      };
      try {
        progress('正在读取实时姿态…');
        const models = await call('robot.subscribe', { hz: 2 });
        const health = await call('robot.health');
        const observed = await waitFrame(() => true, Number.isFinite(afterTime) ? afterTime : -Infinity, 2000, '无法确认最新姿态，未发送切换指令');
        const known = ['stand', 'walk', 'sit', 'rise', 'standup', 'homing', 'held', 'limp', 'limp_wait', 'limp_pose', 'disabled', 'none', 'protection', 'ground_pick', 'kick_left', 'kick_right', 'roulade'];
        requireValue(known.includes(observed.policy), '板端姿态未知，未发送切换指令');
        requireValue(health.healthy === true && health.imu?.ready === true, health.reason || '机器人或 IMU 未就绪');
        const stable = ['sit', 'stand', 'walk'].includes(observed.policy);
        if (stable) requireValue(health.torque_off === false && observed.safety?.fallen !== true && observed.safety?.limp !== true, '无法确认鸭子正在稳定保持姿态');
        const result = (value, unchanged = false) => {
          requireValue(value.safety?.fallen !== true && value.safety?.limp !== true, '目标姿态尚未稳定，请检查鸭子状态');
          return { accepted: true, target, confirmed: true, unchanged, policy: value.policy };
        };
        if (target === 'sit' && observed.policy === 'sit' || target === 'stand' && ['stand', 'walk'].includes(observed.policy)) return result(observed, true);
        if (target === 'stand' && ['rise', 'standup'].includes(observed.policy)) {
          progress('正在起身，等待完成；不会重复触发。');
          const completed = await waitFrame(value => ['stand', 'walk', 'protection', 'held', 'limp', 'none'].includes(value.policy), observed.t, 14000, '14 秒内未确认起身完成；不会自动重发');
          requireValue(['stand', 'walk'].includes(completed.policy), '起身过程已中断，请检查鸭子状态');
          return result(completed);
        }
        const toggle = target === 'sit' || observed.policy === 'sit';
        if (toggle) {
          requireValue(target === 'stand' || ['stand', 'walk'].includes(observed.policy), '当前动作未结束或鸭子未站稳，不能执行坐下');
          requireValue(!models.unavailable && modelPath(models.sitstand), models.unavailable || '板端未配置坐站模型');
          await call('robot.stop');
          // Re-read after stopping: an old posture must never choose the direction of a toggle.
          const stopped = await waitFrame(() => true, observed.t, 2000, '停止后未收到新的姿态，未发送坐站切换');
          requireValue(stopped.policy === observed.policy || ['stand', 'walk'].includes(observed.policy) && ['stand', 'walk'].includes(stopped.policy), '姿态已变化，请重新说出目标姿态');
          requireValue(stopped.safety?.fallen !== true && stopped.safety?.limp !== true, '鸭子姿态不稳定，未发送坐站切换');
          progress(target === 'sit' ? '正在坐下，等待板端状态…' : '正在从坐姿站起，等待板端状态…');
          const accepted = await call('robot.do', { skill: 'sit_toggle' });
          requireValue(accepted.accepted === true, '板端未确认接受坐站切换；不会自动重发');
          const completed = await waitFrame(value => (target === 'sit' ? value.policy === 'sit' : ['stand', 'walk'].includes(value.policy))
            || ['protection', 'held', 'limp', 'none', 'disabled'].includes(value.policy), stopped.t, 14000, '14 秒内未确认目标姿态；不会自动重发');
          requireValue(target === 'sit' ? completed.policy === 'sit' : ['stand', 'walk'].includes(completed.policy), '姿态切换已中断，请检查鸭子状态');
          return result(completed);
        }
        progress('正在进入起身流程…');
        await DuckWebBackend.standUp(rtc.rpc.bind(rtc), { basicEnable, current: () => current() && rtc.isOpen(), progress, submitted: () => { standupSince = lastTime; } });
        if (basicEnable) standupSince = lastTime;
        const completed = await waitFrame(value => {
          if (basicEnable) return ['stand', 'walk', 'protection'].includes(value.policy);
          return sawStandUp && ['stand', 'walk', 'protection', 'held', 'limp', 'none'].includes(value.policy);
        }, standupSince, 14000, '14 秒内未确认起身完成；不会自动重发');
        requireValue(['stand', 'walk'].includes(completed.policy), '起身未完成，请检查鸭子状态');
        return result(completed);
      } finally { unsubscribe(); }
    }

    async setPosture(target, options = {}) {
      requireValue(!this.powerPending, '电源操作已提交，控制已暂停');
      requireValue(!this.standUpActive, '姿态请求正在处理，请勿重复触发');
      this.cancelManual(); this.stopSkill(); this.cancelMouth();
      const version = ++this.standUpVersion;
      this.standUpActive = true;
      try {
        return await DuckWebBackend.setPosture(this.rtc, target, { ...options, afterTime: this.lastRobotTime, basicEnable: this.upstreamRust,
          current: () => version === this.standUpVersion && this.standUpActive && !this.powerPending && (!options.current || options.current()) });
      } finally { if (version === this.standUpVersion) this.standUpActive = false; }
    }

    async feature(name) {
      try { return await this.call(`robot.${name}`, {}); }
      catch (error) {
        if (error.code !== -32601) throw error;
        return { accepted: false, available: false, enabled: false, state: 'unavailable', reason: `板端未提供${name === 'speech' ? '语音' : '视觉'}接口` };
      }
    }

    setVoice(value, version = this.voiceVersion) {
      if (version !== this.voiceVersion) return;
      this.voiceKnown = typeof value.enabled === 'boolean';
      // Only trust an explicit response. A missing RPC also makes feature() return
      // unavailable, but cannot establish that this device lacks voice control.
      this.noBoardSpeech = value.available === false && value.enabled === false
        && value.state === 'unavailable' && value.accepted !== false;
      this.voice = { ...value, available: value.available === true, enabled: value.enabled === true,
        running: value.enabled === true && value.state === 'on', paused_for_audio: false, status: value.state || 'unknown', reason: value.reason || '' };
      this.capabilities.voice = this.voice.available;
    }

    static isSe9(info) {
      return info?.platform === 'esp32s3' && info.variant === 'se9' && info.axes === 9;
    }

    get se9() { return DuckWebBackend.isSe9(this.info); }

    // Rust configd reports name, serial and uptime. Its robot.subscribe exposes the
    // active gait as walk even in roller mode. Older ESP32 builds add a roller slot.
    get rust() {
      return !this.info.platform && Number.isFinite(this.info.uptime_seconds)
        && !Object.prototype.hasOwnProperty.call(this.models, 'roller');
    }

    // Rust omits skills when the list is empty. Check for the missing extension
    // methods before sending enable. Never retry a power request on timeout.
    get upstreamRust() {
      return this.rust && !this.audioState && this.voice.accepted === false
        && (Array.isArray(this.models.skills) || this.vision.accepted === false);
    }

    get directJoystick() {
      const legacy = !this.info.platform && /^[0-9a-f]{12}$/i.test(this.info.serial || '')
        && Object.prototype.hasOwnProperty.call(this.models, 'roller');
      return (this.se9 || legacy) && this.noBoardSpeech === true && !this.voice.enabled && !this.voiceChanging;
    }

    get steeringEsp32() { return Boolean(this.joystick && this.directJoystick); }

    joystickWindow() {
      if (this.rtc.dc?.bufferedAmount > 0) return 0;
      if (this.rtc.dc?.ordered !== true) return 1;
      // Bound unacknowledged movement on the ordered channel.
      return this.directJoystick ? 4 : 3;
    }

    joystickIssue() {
      const stick = this.joystick;
      if (!stick) return '';
      if (this.voice.enabled) return UNSUPPORTED.voiceManual;
      const now = performance.now();
      if (now - stick.lastSent >= JOYSTICK_GAP_MS)
        return '控制通道延迟过高，已请求归零。请松手检查连接后再推。';
      if (stick.lastAck != null && now - stick.lastAck >= JOYSTICK_GAP_MS)
        return `运动确认已中断 ${Math.round(now - stick.lastAck)} ms，已请求归零。请松手检查连接后再推。`;
      return '';
    }

    async initialize() {
      await this.rtc.waitOpen(20000);
      const [info, models] = await Promise.all([this.call('system.info'), this.call('robot.subscribe', { hz: 2 })]);
      this.info = info; this.models = models;
      await Promise.all([this.refreshStatus(), this.refreshAudioLibrary()]);
      return this.status();
    }

    notification(method, value) {
      if (method !== 'robot.state' || !value || typeof value !== 'object') return;
      this.state = value;
      // Repeating an old robot timestamp must not make telemetry look live.
      if (Number.isFinite(value.t) && value.t !== this.lastRobotTime) {
        this.lastRobotTime = value.t; this.stateAt = Date.now();
        const skill = this.timedSkill;
        if (skill?.sent) {
          if (value.policy === skill.name || skill.name === 'handstand' && value.policy === 'handstand_setup') {
            skill.observed = true;
          } else if (skill.observed) {
            this.clearSkill(false);
          } else if (!UPRIGHT_POLICIES.includes(value.policy)) {
            this.stopSkill();
          }
        }
      }
    }

    async refreshStatus(periodic = false) {
      const voiceVersion = this.voiceVersion;
      // Fixed ESP32 capabilities were negotiated at login. Share the ordered
      // channel with health, including while releasing a stick or standing still.
      const quiet = this.directJoystick && (this.steeringEsp32 || (periodic && !this.mode.switching && !this.models.unavailable));
      const mode = quiet ? this.mode : await this.call('robot.mode');
      if (quiet || this.steeringEsp32) {
        this.health = await this.call('robot.health');
        this.healthAt = Date.now();
        // SE9 sends a fresh STA snapshot with health, including while steering.
        this.network = this.health.network || null;
        return this.status();
      }
      // Read completion first so health cannot retain the error from the preceding load.
      const [health, network, speech, vision] = await Promise.all([
        this.call('robot.health'), this.call('net.status'), this.joystick ? null : this.feature('speech'), this.feature('vision'), this.refreshAudio()
      ]);
      if (mode.switching !== true && (this.mode.mode && this.mode.mode !== mode.mode
        || this.mode.switching === true || this.models.unavailable || health.healthy === false)) {
        this.models = await this.call('robot.subscribe', { hz: 2 });
      }
      this.health = health; this.healthAt = Date.now(); this.mode = mode; this.network = network;
      if (speech) this.setVoice(speech, voiceVersion);
      this.vision = vision;
      return this.status();
    }

    modelStatus() {
      const slots = { ...this.modelLibrary?.slots };
      for (const slot of [...SLOTS, ...TIMED_SKILLS]) {
        if (TIMED_SKILLS.includes(slot) || !(slot in slots)) {
          const listed = !this.se9 && ACTIONS.includes(slot) && Array.isArray(this.models.skills)
            && this.models.skills.includes(slot);
          slots[slot] = { id: listed ? slot : null, path: modelPath(this.models[slot]) };
        }
      }
      const mode = this.mode.mode;
      const loaded = this.mode.switching || !['walk', 'roller'].includes(mode) ? null : {};
      if (loaded && !this.models.unavailable) {
        for (const slot of SLOTS) loaded[slot === 'walk' && mode === 'roller' ? 'roller' : slot] = modelPath(this.models[slot]);
      }
      if (this.modelLibrary) return { loaded, loaded_mode: mode, ...this.modelLibrary, slots, unavailable: this.models.unavailable || null };
      return { ok: true, items: [], slots, loaded, loaded_mode: mode, training: null, rollback_available: false,
        unavailable: this.models.unavailable || null, reason: this.modelLibraryReason, capabilities: { ...this.capabilities } };
    }

    async refreshModelLibrary() {
      if (!this.modelLibraryRequest) return this.modelStatus();
      if (this.modelLibraryRefresh) return this.modelLibraryRefresh;
      const version = ++this.modelLibraryVersion;
      const refresh = this.readModelLibrary(version);
      this.modelLibraryRefresh = refresh;
      try { return await refresh; }
      finally { if (this.modelLibraryRefresh === refresh) this.modelLibraryRefresh = null; }
    }

    async readModelLibrary(version) {
      // Older boards share one permit for listing and mutating models. Retry reads only.
      const delays = [150, 350];
      for (let attempt = 0; ; attempt++) {
        try {
          const value = await this.modelLibraryRequest('GET', '/api/models');
          if (version !== this.modelLibraryVersion) return this.modelStatus();
          requireValue(value?.models_manage === true && Array.isArray(value.items) && value.slots
            && typeof value.slots === 'object' && !Array.isArray(value.slots) && typeof value.training === 'string'
            && value.training.length > 0, value?.error || UNSUPPORTED.models);
          this.modelLibrary = value;
          this.capabilities.modelsManage = true;
        } catch (error) {
          if (version !== this.modelLibraryVersion) return this.modelStatus();
          // WifiNetwork.failure prefixes the board response with route details.
          const busy = /(?:^|。)(?:模型维护正在进行|模型库正在)/.test(error.message);
          if (busy && attempt < delays.length && !documentHidden()) {
            await new Promise(resolve => setTimeout(resolve, delays[attempt]));
            if (version !== this.modelLibraryVersion || documentHidden() || this.rtc.isOpen?.() === false) return this.modelStatus();
            continue;
          }
          if (busy && this.modelLibrary) throw error;
          this.modelLibrary = null;
          this.capabilities.modelsManage = false;
          this.modelLibraryReason = error.message || '模型库暂时不可用，请刷新重试。';
        }
        return this.modelStatus();
      }
    }

    audioStatus() {
      const library = this.audioLibrary;
      this.capabilities.uploads = library.uploads === true && this.audioState?.file_audio === true;
      this.capabilities.audioFiles = this.capabilities.uploads;
      this.capabilities.builtinOverrides = this.capabilities.uploads && this.audioState?.builtin_overrides === true;
      // The upstream Rust robot.sound enum has seven tags. The fork adds laugh.
      const common = { items: library.items, tags: TAGS.filter(tag => !this.upstreamRust || tag !== 'laugh'), overrides: library.overrides,
        uploads: this.capabilities.uploads, builtin_overrides: this.capabilities.builtinOverrides,
        library_reason: library.library_reason || (!this.capabilities.uploads ? UNSUPPORTED.files : '') };
      if (this.audioState) {
        const audio = this.audioState;
        const fileId = audio.file_id || (typeof audio.playing === 'string' && !TAGS.includes(audio.playing) ? audio.playing : null);
        const playing = fileId ? library.items.find(item => item.id === fileId) || { id: fileId, name: '自定义语音' }
          : typeof audio.playing === 'string' ? { tag: audio.playing, ...(library.overrides[audio.playing] ? { name: library.overrides[audio.playing].name } : {}) } : null;
        return { ok: true, ...common, playing,
          mouth: audio.mouth === true, playback_state: audio.state, error: audio.state === 'error' ? audio.reason || '板端播放失败' : null,
          reason: audio.reason || '', capabilities: { ...this.capabilities } };
      }
      return { ok: true, ...common, playing: null, mouth: false,
        playback_state: 'unknown', reason: '网页接口不报告音频是否仍在播放', capabilities: { ...this.capabilities } };
    }

    async refreshAudioLibrary() {
      if (this.se9 || !this.audioLibraryRequest) return;
      const version = ++this.libraryVersion;
      try {
        const library = await this.audioLibraryRequest('GET', '/api/audio');
        if (version !== this.libraryVersion) return;
        requireValue(library && library.uploads === true && Array.isArray(library.items)
          && library.overrides && typeof library.overrides === 'object' && !Array.isArray(library.overrides),
        library?.error || UNSUPPORTED.files);
        this.audioLibrary = { items: library.items, overrides: library.overrides, uploads: true, library_reason: '' };
      } catch (error) {
        if (version !== this.libraryVersion) return;
        this.audioLibrary = { ...this.audioLibrary, uploads: false,
          library_reason: error.message || '音频库暂时不可用，请刷新重试' };
      }
    }

    setAudio(value, version = this.audioVersion) {
      if (version !== this.audioVersion) return;
      requireValue(value && typeof value.available === 'boolean' && typeof value.mouth_audio === 'boolean'
        && typeof value.stop_supported === 'boolean' && ['idle', 'queued', 'playing', 'error'].includes(value.state), '板端音频状态无效');
      this.audioState = value;
      this.capabilities.audioPlayback = value.available;
      this.capabilities.mouthAudio = value.available && value.mouth_audio;
      this.capabilities.idleMouthAudio = this.capabilities.mouthAudio && value.mouth_idle === true;
      this.capabilities.audioStop = value.stop_supported;
    }

    async refreshAudio() {
      const version = this.audioVersion;
      try { this.setAudio(await this.call('robot.audio', { op: 'status' }), version); }
      catch (error) {
        if (error.code !== -32601) throw error;
        if (version === this.audioVersion) {
          this.audioState = null; this.capabilities.mouthAudio = false; this.capabilities.idleMouthAudio = false;
          this.capabilities.audioStop = false;
          this.capabilities.audioPlayback = true;
        }
      }
      return this.audioStatus();
    }

    detectionStatus() {
      return { ok: true, enabled: this.vision.enabled === true, available: false,
        state: this.vision.state || 'unavailable', reason: this.vision.reason || UNSUPPORTED.detection,
        read_only_stream: true, capabilities: { ...this.capabilities } };
    }

    status() {
      const control = { ...this.controlState, manual_active: this.manualUntil > Date.now(), stop_latched: false };
      return { ok: true, name: this.info.name || 'DUCK', serial: this.info.serial || null, health: this.health,
        state: this.state, network: this.network, mode: this.mode, voice: { ...this.voice }, control,
        audio: this.audioStatus(), detection: this.detectionStatus(), models: this.modelStatus(),
        capabilities: { ...this.capabilities }, simulated: false,
        telemetry_stale: !this.rtc.isOpen() || !this.stateAt || Date.now() - this.stateAt > 2500,
        error: this.models.unavailable || null, unsupported: { ...UNSUPPORTED } };
    }

    async request(method, path, body = {}) {
      if (method === 'GET') {
        if (path === '/api/status') return this.refreshStatus();
        if (path === '/api/models') return this.refreshModelLibrary();
        if (path === '/api/audio') { await Promise.all([this.refreshAudio(), this.refreshAudioLibrary()]); return this.audioStatus(); }
        if (path === '/api/detection') return this.detectionStatus();
        if (path === '/api/voice') return { ok: true, voice: { ...this.voice } };
      }
      if (method === 'POST') {
        requireValue(!this.powerPending, '电源操作已提交，控制暂停；请等待鸭子重启或开机后重新连接');
        if (path === '/api/system/power') {
          requireValue(['reboot', 'shutdown'].includes(body.action), '电源操作无效');
          this.cancelStandUp(); this.cancelManual(); this.stopSkill(); this.powerPending = true; this.mouthVersion++;
          if (this.capabilities.voice) {
            const version = ++this.voiceVersion;
            const speech = await this.call('robot.speech', { enabled: false });
            requireValue(speech.enabled === false, '语音控制尚未关闭，未提交电源操作');
            this.setVoice(speech, version);
          }
          if (this.capabilities.audioStop) {
            const version = ++this.audioVersion;
            this.setAudio(await this.call('robot.audio', { op: 'stop' }), version);
          }
          await this.call('robot.stop');
          const result = await this.call(body.action === 'reboot' ? 'system.reboot' : 'robot.shutdown');
          requireValue(body.action === 'reboot' ? Number.isFinite(result.in_seconds) && result.in_seconds >= 0 : result.accepted === true, '板端未确认接受电源操作');
          return { ok: true, accepted: true, action: body.action };
        }
        if (path === '/api/control') return this.control(body);
        if (path === '/api/voice') {
          requireValue(typeof body.enabled === 'boolean', '语音开关必须为布尔值');
          if (!this.capabilities.voice) unsupported(this.voice.reason || '当前板端不支持语音控制');
          requireValue(!this.voiceChanging, '语音开关正在切换，请稍后操作');
          this.cancelStandUp(); this.cancelManual(); this.stopSkill();
          const version = ++this.voiceVersion;
          this.voiceChanging = true;
          try {
            if (body.enabled && this.audioState) {
              const audio = await this.refreshAudio();
              requireValue(!audio.playing && !['queued', 'playing'].includes(audio.playback_state), '声音正在播放，请先停止播放再开启语音控制');
            }
            requireValue(!this.powerPending && version === this.voiceVersion, '操作已取消，请重新确认语音开关');
            this.voiceKnown = false;
            const value = await this.call('robot.speech', { enabled: body.enabled });
            this.setVoice(value, version);
          } finally { this.voiceChanging = false; }
          return { ok: true, voice: { ...this.voice } };
        }
        if (path === '/api/audio/play') {
          const custom = body.id !== undefined;
          const { tags } = this.audioStatus();
          if (custom) {
            if (!this.capabilities.audioFiles) unsupported(UNSUPPORTED.files);
            requireValue(body.tag === undefined && typeof body.id === 'string' && this.audioLibrary.items.some(item => item.id === body.id), '请选择音频库中的有效文件');
          } else if (!tags.includes(body.tag)) unsupported('声音用途无效');
          if (!custom && this.audioLibrary.overrides[body.tag] && !this.capabilities.builtinOverrides) unsupported(UNSUPPORTED.files);
          requireValue(body.mouth === undefined || typeof body.mouth === 'boolean', '嘴部联动开关必须为布尔值');
          if (body.mouth === true && !this.capabilities.mouthAudio) unsupported(UNSUPPORTED.mouthAudio);
          requireValue(this.capabilities.audioPlayback, this.audioState?.reason || '板端声音播放不可用');
          requireValue(!this.voiceChanging, '语音开关正在切换，请稍后播放');
          const version = this.voiceVersion, audioVersion = ++this.audioVersion;
          this.setVoice(await this.feature('speech'), version);
          requireValue(version === this.voiceVersion, '语音状态已变化，请重新确认播放');
          requireValue(!this.powerPending, '电源操作已提交，播放已取消');
          requireValue(audioVersion === this.audioVersion, '播放请求已取消，请重新选择');
          if (this.voice.enabled) unsupported(UNSUPPORTED.audioVoice);
          if (this.audioState) this.setAudio(await this.call('robot.audio', { op: 'play', ...(custom ? { file_id: body.id } : { tag: body.tag }), mouth: body.mouth === true }), audioVersion);
          else await this.call('robot.sound', { tag: body.tag });
          return { ok: true, audio: this.audioStatus(), voice: { ...this.voice } };
        }
        if (path === '/api/audio/stop') {
          if (!this.capabilities.audioStop) unsupported(UNSUPPORTED.audioStop);
          const version = ++this.audioVersion;
          this.setAudio(await this.call('robot.audio', { op: 'stop' }), version);
          return { ok: true, audio: this.audioStatus() };
        }
        if (path === '/api/detection') unsupported(UNSUPPORTED.detection);
      }
      if (method === 'DELETE' && path.startsWith('/api/audio/')) {
        requireValue(!this.powerPending, '电源操作已提交，控制已暂停');
        this.audioStatus();
        if (!this.capabilities.audioFiles) unsupported(UNSUPPORTED.files);
        const override = path.match(/^\/api\/audio\/overrides\/([a-z_]+)$/);
        const file = path.match(/^\/api\/audio\/([a-zA-Z0-9_-]+)$/);
        requireValue(override ? TAGS.includes(override[1]) && this.capabilities.builtinOverrides
          : file && this.audioLibrary.items.some(item => item.id === file[1]), '音频操作目标无效');
        const result = await this.audioLibraryRequest(method, path);
        await this.refreshAudioLibrary();
        return result;
      }
      if (path === '/api/models' || path.startsWith('/api/models/')) {
        if (!this.capabilities.modelsManage) unsupported(this.modelLibraryReason);
        const items = this.modelLibrary.items;
        if (method === 'POST' && path === '/api/models/apply') {
          requireValue(body.rollback === true ? this.modelLibrary.rollback_available === true
            : items.some(item => item.id === body.id && item.slot === body.slot && (!item.in_use || item.needs_named_path === true
              || Boolean(this.modelLibrary.recovery))), '请选择可应用的模型或有效的回滚配置。');
        } else {
          const file = /^\/api\/models\/([0-9a-f]{24})$/.exec(path);
          requireValue(method === 'DELETE' && file && items.some(item => item.id === file[1] && !item.in_use && !item.rollback_protected), '当前模型不可删除。');
        }
        // A refresh after a mutation must not join a pre-mutation read.
        this.modelLibraryVersion++;
        this.modelLibraryRefresh = null;
        return this.modelLibraryRequest(method, path, body);
      }
      if (path === '/api/audio' || path.startsWith('/api/audio/')) unsupported(UNSUPPORTED.files);
      unsupported('当前网页模式没有此接口');
    }

    clearSkill(cancelled = true) {
      const skill = this.timedSkill;
      if (skill) {
        skill.cancelled = cancelled;
        clearTimeout(skill.timer);
      }
      this.timedSkill = null;
      return skill;
    }

    stopSkill() {
      if (this.clearSkill()?.sent && this.rtc.isOpen()) {
        this.call('robot.stop').catch(() => {});
      }
    }

    async startTimedSkill(name) {
      requireValue(!documentHidden(), '请返回 APP 前台再执行动作');
      requireValue(!this.models.unavailable && modelPath(this.models[name]), '板端尚未提供此动作模型');
      requireValue(this.mode.mode === 'walk' && !this.mode.switching, '请先切换到步行模式');
      requireValue(!this.voiceChanging, '语音开关正在切换，请稍后操作');
      const skill = { name, sent: false, observed: false, timer: null };
      this.timedSkill = skill;
      const check = () => requireValue(this.timedSkill === skill && this.rtc.isOpen()
        && !documentHidden() && !this.powerPending, '动作已取消');
      try {
        const voiceVersion = this.voiceVersion;
        this.setVoice(await this.feature('speech'), voiceVersion);
        check();
        requireValue(!this.voice.enabled, '请先关闭板载语音控制');
        const { policy, move, safety } = this.state;
        const gravityZ = safety?.gravity?.[2];
        const upright = Date.now() - this.stateAt <= 1000 && UPRIGHT_POLICIES.includes(policy)
          && !safety?.fallen && !safety?.limp && Number.isFinite(gravityZ) && gravityZ <= -.8;
        requireValue(upright && this.health.healthy === true && this.health.imu?.ready === true
          && this.health.torque_off === false && move?.applied?.length === 3
          && move.applied.every(value => typeof value === 'number' && Math.abs(value) <= .05),
        '请先起身并保持原地站稳，再执行动作');
        await this.call('robot.move', NEUTRAL_MOVE);
        check();
        skill.sent = true;
        const startedAt = Date.now();
        const deadline = startedAt + (name === 'handstand' ? 36000 : 1800);
        const keepAlive = async () => {
          if (this.timedSkill !== skill) return;
          const now = Date.now();
          if (!this.rtc.isOpen() || documentHidden() || now >= deadline || now - this.stateAt > 1500
            || !skill.observed && now - startedAt >= 1500) {
            this.stopSkill();
            return;
          }
          try { await this.call('robot.move', NEUTRAL_MOVE); }
          catch (_) { if (this.timedSkill === skill) this.stopSkill(); return; }
          if (this.timedSkill === skill) skill.timer = setTimeout(keepAlive, 100);
        };
        const pending = this.call('robot.do', { skill: name });
        skill.timer = setTimeout(keepAlive, 100);
        const result = await pending;
        requireValue(result.accepted === true, '板端未确认动作请求');
        requireValue(this.rtc.isOpen() && !skill.cancelled, '动作已取消');
        return { accepted: true, action: name };
      } catch (error) {
        if (this.timedSkill === skill) this.stopSkill();
        throw error;
      }
    }

    async control(body, { fromPhoneVoice = false } = {}) {
      requireValue(body && typeof body === 'object', '控制请求无效');
      requireValue(!this.powerPending, '电源操作已提交，控制已暂停');
      const kind = body.kind;
      if (kind === 'action') requireValue(!this.timedSkill, '当前动作尚未完成，请先停止');
      if (['stop', 'relax'].includes(kind)) {
        this.clearSkill(); this.cancelStandUp(); this.cancelMouth();
      } else if (['manual', 'enable', 'init', 'posture', 'mode'].includes(kind)) {
        this.stopSkill();
      }
      requireValue(!this.standUpActive || ['stop', 'relax', 'release'].includes(kind), '起身请求正在处理，请稍后操作');
      if (kind === 'mode') requireValue(['walk', 'roller'].includes(body.mode), '运动模式无效');
      if ((kind === 'manual' && fromPhoneVoice) || ['release', 'stop', 'relax', 'enable', 'init', 'action', 'posture', 'mode'].includes(kind)) this.cancelManual();
      const epoch = this.motionEpoch;
      if (kind === 'manual') {
        const velocity = manualVelocity(body);
        let stick = null;
        if (velocity.some(value => value !== 0)) {
          requireValue(!this.voiceChanging, '语音开关正在切换，请稍后手动操作');
          // A phone voice command can outlive its recording. Touch input is
          // already sampled by ManualSender and never waits for a speech RPC.
          if (fromPhoneVoice && !this.directJoystick) {
            const queuedAt = performance.now(), voiceVersion = this.voiceVersion;
            const speech = await this.feature('speech');
            requireValue(epoch === this.motionEpoch && voiceVersion === this.voiceVersion && performance.now() - queuedAt <= 250,
              '语音移动指令已取消或过期，请重新操作');
            this.setVoice(speech, voiceVersion);
          }
          requireValue(this.voiceKnown, '尚未确认板载语音开关，请刷新设备状态');
          if (this.voice.enabled) unsupported(UNSUPPORTED.voiceManual);
          if (!fromPhoneVoice) {
            const issue = this.joystickIssue();
            if (issue) throw new Error(issue);
            if (documentHidden() || !this.joystickWindow()) return { ok: true, skipped: true };
            stick = this.joystick ??= { lastAck: null };
          }
        }
        const sentAt = Date.now(), sequence = ++this.moveSequence, started = performance.now();
        if (stick) {
          stick.lastSent = started;
          stick.lastAck ??= stick.lastSent;
        }
        const reply = await this.call('robot.move', { vx: velocity[0], vy: velocity[1], vyaw: velocity[2] });
        if (epoch === this.motionEpoch && sequence > this.lastMoveAck) {
          if (stick) {
            const now = performance.now();
            if (this.directJoystick) {
              requireValue(reply.accepted === true, 'ESP32 未确认接收运动指令');
              // A delayed batch may begin with an expired reply, then contain
              // fresh accepted moves. Never renew the watchdog from an old one.
              if (now - started >= JOYSTICK_GAP_MS) return { ok: true, skipped: true };
            } else {
              const issue = this.joystickIssue();
              if (issue) throw new Error(issue);
            }
            stick.lastAck = now;
          }
          this.lastMoveAck = sequence;
          this.manualUntil = velocity.some(value => value !== 0) ? sentAt + 500 : 0;
          this.controlState.velocity = velocity;
        }
      } else if (kind === 'release') {
        const reply = await this.call('robot.move', { vx: 0, vy: 0, vyaw: 0 });
        if (this.directJoystick) requireValue(reply.accepted === true, 'ESP32 未确认接收归零指令');
        if (epoch === this.motionEpoch) { this.manualUntil = 0; this.controlState.velocity = [0, 0, 0]; }
      } else if (kind === 'stop' || kind === 'relax') {
        await this.call(kind === 'stop' ? 'robot.stop' : 'robot.relax');
        if (epoch === this.motionEpoch) { this.manualUntil = 0; this.controlState.velocity = [0, 0, 0]; }
      } else if (kind === 'mode') {
        const speech = await this.feature('speech');
        requireValue(speech.enabled === false, '切换运动模式前请先关闭板载语音控制');
        requireValue(epoch === this.motionEpoch && !this.powerPending, '模式切换已取消');
        await this.call('robot.stop');
        requireValue(epoch === this.motionEpoch && !this.powerPending, '模式切换已取消');
        const result = await this.call('robot.setMode', { mode: body.mode });
        requireValue(result.accepted === true, result.reason || '板端未确认接受模式切换，不会自动重发');
        return { ok: true, mode_switch: { accepted: true, target: body.mode }, control: { ...this.controlState } };
      } else if (kind === 'enable') {
        await this.standUp();
      } else if (kind === 'init') {
        this.cancelMouth();
        await this.call('robot.stop');
        requireValue(epoch === this.motionEpoch && !this.powerPending, '初始化已取消');
        const result = await this.call('robot.init');
        requireValue(result.accepted === true, '板端未确认接受初始化；不会自动重发');
      } else if (kind === 'posture') {
        const posture = await this.setPosture(body.target);
        return { ok: true, posture, control: { ...this.controlState }, capabilities: { ...this.capabilities } };
      } else if (kind === 'head') {
        requireValue(body.head && typeof body.head === 'object' && Object.keys(body.head).every(key => HEAD.includes(key)), '头部参数无效');
        const head = {};
        for (const key of HEAD) head[key] = finite(body.head[key] === undefined ? 0 : body.head[key], -.6, .6, key);
        await this.call('robot.head', head);
      } else if (kind === 'gesture') {
        requireValue(this.se9 && ['nod', 'shake'].includes(body.action), '当前设备不支持此头部动作');
        const reply = await this.call('robot.do', { skill: body.action });
        requireValue(reply.accepted === true, '鸭子未确认头部动作');
      } else if (kind === 'mouth') {
        const open = finite(body.open, 0, 1, '嘴部开度'), version = ++this.mouthVersion;
        if (this.audioState) {
          const audio = await this.refreshAudio();
          requireValue(!this.powerPending && version === this.mouthVersion, '嘴部指令已取消');
          if (audio.playing && audio.mouth) {
            const audioVersion = ++this.audioVersion;
            this.setAudio(await this.call('robot.audio', { op: 'stop' }), audioVersion);
          }
        }
        requireValue(!this.powerPending && version === this.mouthVersion, '嘴部指令已取消');
        await this.call('robot.mouth', { open });
      } else if (kind === 'action') {
        requireValue(ACTIONS.includes(body.action) || TIMED_SKILLS.includes(body.action), '网页模式不支持此动作');
        if (TIMED_SKILLS.includes(body.action)) {
          const motion = await this.startTimedSkill(body.action);
          return { ok: true, motion, control: { ...this.controlState }, capabilities: { ...this.capabilities } };
        }
        await this.call('robot.do', { skill: body.action });
      } else unsupported('当前网页模式不支持此控制类型');
      return { ok: true, control: { ...this.controlState, manual_active: this.manualUntil > Date.now(), stop_latched: false }, capabilities: { ...this.capabilities } };
    }

    cancelManual() { this.motionEpoch++; this.joystick = null; this.manualUntil = 0; this.controlState.velocity = [0, 0, 0]; }
    cancelMouth() { this.mouthVersion++; }
    cancelPendingAudio() { this.audioVersion++; }
    cancelStandUp() { this.standUpVersion++; this.standUpActive = false; }
    dispose() { this.stopSkill(); this.cancelStandUp(); this.cancelManual(); this.audioVersion++; this.libraryVersion++; this.modelLibraryVersion++; this.modelLibraryRefresh = null; this.mouthVersion++; this.voiceVersion++; if (this.unsubscribe) this.unsubscribe(); this.unsubscribe = null; }
    close() { this.dispose(); }
  }
  return { DuckWebBackend };
});
