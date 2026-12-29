(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.DuckCore = api;
})(typeof globalThis === 'object' ? globalThis : this, function () {
  'use strict';

  const ACTIONS = [
    { id: 'sit_toggle', slot: 'sitstand', name: '坐下 / 站起', icon: '↕' },
    { id: 'ground_pick', slot: 'ground_pick', name: '低头啄食', icon: '⌄' },
    { id: 'kick_left', slot: 'kick_left', name: '向左踢腿', icon: '↖' },
    { id: 'kick_right', slot: 'kick_right', name: '向右踢腿', icon: '↗' },
    { id: 'roulade', slot: 'roulade', name: '翻滚', icon: '↻' },
    { id: 'handstand', slot: 'handstand', name: '倒立', icon: '↧', webMotion: true, hint: '按下后托稳翻转' },
    { id: 'hop_stable', slot: 'hop_stable', name: '跳跃', icon: '↟', webMotion: true, hint: '原地站稳后向前跳' }
  ];
  const SLOTS = { walk: '行走', roller: '轮滑', stand: '站立', sitstand: '坐下 / 站起', ground_pick: '啄食', kick_left: '左踢腿', kick_right: '右踢腿', roulade: '翻滚' };
  const POLICY_NAMES = { joints: '舵机调节', walk: '行走', stand: '站立', standup: '起身中', protection: '保护中', sitstand: '坐站切换', sit: '坐姿', held: '待命', disabled: '未启用', ground_pick: '啄食', kick_left: '左踢腿', kick_right: '右踢腿', roulade: '翻滚',
    handstand_setup: '等待翻转', handstand: '倒立中', hop_stable: '跳跃中', motion_hold: '动作已停，待扶正' };
  const clamp = (n, lo, hi) => Math.max(lo, Math.min(hi, n));
  const speed = (value, max) => Number.isFinite(value) && value >= 0.01 && value <= max ? value : 0.1;
  const bounded = (value, min, max, fallback) => Number.isFinite(value) && value >= min && value <= max ? value : fallback;

  function policyLabel(state, health) {
    if (health && health.torque_off === true) return '已卸力';
    return state && Object.prototype.hasOwnProperty.call(POLICY_NAMES, state.policy) ? POLICY_NAMES[state.policy] : '状态未知';
  }

  function powerLabels(health) {
    const board = health && health.power_board, battery = health && health.battery;
    const source = battery && ({ power_board: '电量检测板', imu: '陀螺仪板', servo: '舵机' })[battery.source];
    const status = !board ? '状态未知' : board.shutdown_acknowledged ? '已确认关机' : board.shutdown_requested ? '检测板请求关机' : board.shutdown_pending ? '低电量，等待关机确认' : board.connected === true ? '在线' : '未连接';
    return { source: source || '来源未知', status };
  }

  function wifiSignal(network) {
    if (network?.state !== 'connected') return '—';
    const { rssi_dbm, signal } = network;
    const readings = [];
    if (Number.isInteger(rssi_dbm) && rssi_dbm >= -126 && rssi_dbm < 0) readings.push(`${rssi_dbm} dBm`);
    if (Number.isInteger(signal) && signal >= 0 && signal <= 100) readings.push(`${signal}%`);
    return readings.join(' · ') || '—';
  }

  function rankDevices(devices, connected) {
    const unique = new Map();
    for (const item of devices || []) {
      if (!item || typeof item.address !== 'string') continue;
      unique.set(item.address, { address: item.address, name: item.name || '未命名 DUCK', rssi: Number.isFinite(item.rssi) ? item.rssi : -127 });
    }
    // An active GATT peripheral may no longer advertise. Never invent a scan RSSI for it.
    if (connected?.address) unique.delete(connected.address);
    const ranked = [...unique.values()].sort((a, b) => b.rssi - a.rssi || a.address.localeCompare(b.address));
    if (connected?.address) ranked.unshift({ address: connected.address, name: connected.name, connected: true });
    return ranked;
  }

  function settings(value) {
    const source = value && typeof value === 'object' ? value : {};
    const ids = ACTIONS.map(a => a.id);
    const order = [...new Set(Array.isArray(source.actionOrder) ? source.actionOrder.filter(id => ids.includes(id)) : [])];
    return {
      actionOrder: [...order, ...ids.filter(id => !order.includes(id))],
      hiddenActions: [...new Set(Array.isArray(source.hiddenActions) ? source.hiddenActions.filter(id => ids.includes(id)) : [])],
      actionsPerPage: [4, 6, 8].includes(source.actionsPerPage) ? source.actionsPerPage : 4,
      linearSpeed: speed(source.linearSpeed, 0.3),
      turnSpeed: speed(source.turnSpeed, 1.5),
      voice: {
        language: source.voice?.language === 'en' ? 'en' : 'zh',
        maxDurationSeconds: bounded(source.voice?.maxDurationSeconds, 1, 120, 30),
        maxSteps: Number.isInteger(source.voice?.maxSteps) ? bounded(source.voice.maxSteps, 1, 400, 100) : 100,
        maxDistanceMeters: bounded(source.voice?.maxDistanceMeters, .1, 20, 5),
        distanceForwardSpeed: bounded(source.voice?.distanceForwardSpeed, .01, .4, 1 / 6),
        distanceBackSpeed: bounded(source.voice?.distanceBackSpeed, .01, .4, 1 / 6),
        distanceSecondsPerMeter: bounded(source.voice?.distanceSecondsPerMeter, 1, 60, 6)
      },
      connectionMode: source.connectionMode === 'service' ? 'service' : 'web',
      host: typeof source.host === 'string' ? source.host : '',
      cameraRotation: [0, 90, 180, 270].includes(source.cameraRotation) ? source.cameraRotation : 0
    };
  }

  function padPoint(clientX, clientY, box) {
    let x = (clientX - box.left - box.width / 2) / (box.width * 0.38);
    let y = (clientY - box.top - box.height / 2) / (box.height * 0.38);
    const magnitude = Math.hypot(x, y);
    if (magnitude > 1) { x /= magnitude; y /= magnitude; }
    if (magnitude < 0.09) return { x: 0, y: 0 };
    return { x, y };
  }

  function velocity(move, turn, limits = {}) {
    const linear = speed(limits.linearSpeed, 0.3), angular = speed(limits.turnSpeed, 1.5);
    return { vx: -move.y * linear, vy: -move.x * linear, vyaw: -turn.x * angular };
  }

  async function coordinatedControl(body, transport) {
    // A timed-out move must never be replayed on a second transport.
    const result = transport.rtc.isOpen()
      ? await transport.rtc.rpc('app.control', await transport.envelope(body), 3000)
      : await transport.http(body);
    if (!result || result.ok === false) throw new Error(result && result.error || '控制服务返回无效数据');
    return result;
  }

  class ManualSender {
    constructor(send, onError, cancel, sendWindow = () => 1) {
      this.send = send;
      this.onError = onError;
      this.cancel = cancel;
      this.generation = 0;
      this.value = { vx: 0, vy: 0, vyaw: 0 };
      this.allowed = false;
      this.sent = false;
      this.sendWindow = sendWindow;
      this.inFlight = new Set();
      this.releasing = false;
    }
    set(value) {
      this.value = value;
      if (!this.moving()) this.release();
    }
    moving() { return Boolean(this.value.vx || this.value.vy || this.value.vyaw); }
    get pending() {
      return this.inFlight.size ? Promise.allSettled(this.inFlight) : null;
    }
    tick() {
      if (!this.allowed || !this.moving() || this.releasing || this.inFlight.size >= this.sendWindow()) return;
      this.sent = true;
      const generation = this.generation;
      const request = Promise.resolve().then(() => {
        if (generation !== this.generation || !this.allowed || !this.moving()) return;
        return this.send({ kind: 'manual', ...this.value });
      });
      this.inFlight.add(request);
      request.catch(error => {
        if (generation !== this.generation) return;
        this.allowed = false;
        this.value = { vx: 0, vy: 0, vyaw: 0 };
        if (this.onError) this.onError(error);
      }).finally(() => { this.inFlight.delete(request); });
    }
    release() {
      this.generation++;
      const generation = this.generation;
      const immediate = this.cancel && this.cancel() === true;
      if (!this.sent || this.releasing) return;
      this.sent = false;
      this.releasing = true;
      const preceding = immediate ? Promise.resolve() : this.pending || Promise.resolve();
      preceding.catch(() => {}).then(() => this.send({ kind: 'release' }))
        // No new sample can start while releasing. Once zero is confirmed,
        // missing replies from the previous gesture must not fill the next window.
        .then(() => { if (immediate) this.inFlight.clear(); })
        .catch(error => { if (generation === this.generation && this.onError) this.onError(error); })
        .finally(() => { this.releasing = false; });
    }
    reset() {
      this.value = { vx: 0, vy: 0, vyaw: 0 };
      this.release();
    }
    suspend() {
      this.generation++;
      if (this.cancel) this.cancel();
      this.allowed = false;
      this.value = { vx: 0, vy: 0, vyaw: 0 };
      this.sent = false;
    }
  }

  // The robot offers SDP and creates its own data channel; opening a second channel is unrouted.
  class DuckRTC {
    constructor(callbacks, transport) {
      this.callbacks = { state() {}, error() {}, track() {}, notification() {}, controlReady() {}, ...callbacks };
      this.transport = transport || { WebSocket: globalThis.WebSocket, RTCPeerConnection: globalThis.RTCPeerConnection };
      this.pending = new Map();
      this.nextId = 1;
      this.epoch = 0;
      this.openWaiters = new Set();
      this.notificationListeners = new Set();
    }
    connect(host, signallingPort = 8443) {
      if (!Number.isInteger(signallingPort) || signallingPort < 1 || signallingPort > 65535) throw new Error('WebSocket 信令端口无效');
      this.close();
      const epoch = ++this.epoch;
      this.callbacks.state('正在连接相机');
      const ws = this.ws = new this.transport.WebSocket(`ws://${host}:${signallingPort}`);
      this.signalChain = Promise.resolve();
      ws.onmessage = event => {
        this.signalChain = this.signalChain.then(async () => {
          if (epoch !== this.epoch) return;
          await this.signal(JSON.parse(event.data));
        }).catch(error => { if (epoch === this.epoch) { this.rejectOpen(error); this.callbacks.error(error); } });
      };
      ws.onerror = () => { if (epoch === this.epoch) { this.rejectOpen(new Error('WebSocket 信令连接失败，请检查 mediad')); this.callbacks.state('相机连接失败，请检查 mediad'); } };
      ws.onclose = () => {
        if (epoch !== this.epoch) return;
        this.dropPeer(new Error('WebSocket 信令已断开'));
        this.callbacks.state('相机已断开');
      };
    }
    send(message) { if (this.ws && this.ws.readyState === 1) this.ws.send(JSON.stringify(message)); }
    async signal(message) {
      switch (message.type) {
        case 'welcome': this.send({ type: 'list' }); break;
        case 'list': {
          const producer = (message.producers || [])[0];
          if (!producer) { this.rejectOpen(new Error('网页服务在线，但未发现控制/视频producer')); this.callbacks.state('相机尚未就绪，无视频源'); return; }
          this.send({ type: 'startSession', peerId: producer.id });
          break;
        }
        case 'sessionStarted': this.sessionId = message.sessionId; this.createPeer(); break;
        case 'peer': {
          if (!this.pc || message.sessionId !== this.sessionId) return;
          const pc = this.pc;
          if (message.sdp) {
            await pc.setRemoteDescription(message.sdp);
            if (pc !== this.pc || message.sessionId !== this.sessionId) return;
            const answer = await pc.createAnswer();
            await pc.setLocalDescription(answer);
            if (pc !== this.pc || message.sessionId !== this.sessionId) return;
            this.send({ type: 'peer', sessionId: message.sessionId, sdp: { type: 'answer', sdp: answer.sdp } });
          } else if (message.ice) {
            await pc.addIceCandidate({ candidate: message.ice.candidate, sdpMLineIndex: message.ice.sdpMLineIndex });
          }
          break;
        }
        case 'endSession': this.dropPeer(new Error('机器人结束了控制会话')); this.callbacks.state('相机服务结束了会话'); break;
        case 'error': throw new Error(message.details || '视频信令错误');
      }
    }
    createPeer() {
      this.dropPeer();
      const pc = this.pc = new this.transport.RTCPeerConnection();
      pc.ontrack = event => { if (pc === this.pc) this.callbacks.track(event.streams[0]); };
      pc.onicecandidate = event => {
        if (pc === this.pc && event.candidate) this.send({ type: 'peer', sessionId: this.sessionId, ice: { candidate: event.candidate.candidate, sdpMLineIndex: event.candidate.sdpMLineIndex } });
      };
      pc.onconnectionstatechange = () => {
        if (pc !== this.pc) return;
        const labels = { connected: '视频已连接', failed: '视频连接失败', disconnected: '视频已断开', connecting: '正在协商视频' };
        const connectionState = pc.connectionState;
        if (connectionState === 'failed') this.dropPeer(new Error('WebRTC 协商失败'));
        else if (connectionState === 'connected' && this.isOpen()) this.resolveOpen();
        this.callbacks.state(labels[connectionState] || '正在连接相机');
      };
      pc.ondatachannel = event => {
        if (pc !== this.pc || (event.channel.label && event.channel.label !== 'control')) return;
        const dc = this.dc = event.channel;
        dc.onopen = () => {
          if (dc !== this.dc) return;
          this.resolveOpen();
          this.callbacks.controlReady();
          this.rpc('media.video').then(value => this.notify('media.video', value)).catch(() => {});
        };
        dc.onmessage = event => {
          if (dc !== this.dc) return;
          try {
            const message = JSON.parse(event.data);
            if (message.id == null) this.notify(message.method, message.params);
            else {
              const waiting = this.pending.get(message.id);
              if (!waiting) return;
              clearTimeout(waiting.timer);
              this.pending.delete(message.id);
              if (message.error) {
                const error = new Error(message.error.message || '机器人拒绝请求');
                error.code = message.error.code;
                if (message.error.data !== undefined) error.data = message.error.data;
                waiting.reject(error);
              }
              else waiting.resolve(message.result);
            }
          } catch (error) { this.callbacks.error(error); }
        };
        dc.onclose = () => {
          if (dc !== this.dc) return;
          this.rejectPending();
          this.rejectOpen(new Error('控制通道已断开'));
          this.callbacks.state('控制通道已断开');
        };
      };
    }
    isOpen() { return Boolean(this.dc && this.dc.readyState === 'open' && !['failed', 'closed', 'disconnected'].includes(this.pc?.connectionState)); }
    waitOpen(timeout = 20000) {
      if (this.isOpen()) return Promise.resolve();
      if (!this.ws || this.ws.readyState >= 2) return Promise.reject(new Error('请先建立 WebSocket 控制连接'));
      return new Promise((resolve, reject) => {
        const waiting = { resolve, reject };
        waiting.timer = setTimeout(() => {
          this.openWaiters.delete(waiting);
          reject(new Error('WebRTC 控制通道连接超时；网页可打开不代表控制已连接'));
        }, timeout);
        this.openWaiters.add(waiting);
      });
    }
    resolveOpen() {
      for (const waiting of this.openWaiters) { clearTimeout(waiting.timer); waiting.resolve(); }
      this.openWaiters.clear();
    }
    rejectOpen(error) {
      for (const waiting of this.openWaiters) { clearTimeout(waiting.timer); waiting.reject(error); }
      this.openWaiters.clear();
    }
    onNotification(listener) { this.notificationListeners.add(listener); return () => this.notificationListeners.delete(listener); }
    notify(method, params) {
      this.callbacks.notification(method, params);
      for (const listener of this.notificationListeners) listener(method, params);
    }
    rpc(method, params = {}, timeout = 10000) {
      if (!['media.video', 'app.control', 'voice.chat', 'system.info', 'net.status', 'robot.subscribe', 'robot.health', 'robot.mode', 'robot.setMode',
        'robot.speech', 'robot.vision', 'robot.move', 'robot.stop', 'robot.head', 'robot.mouth', 'robot.enable',
        'robot.init', 'robot.relax', 'robot.do', 'robot.sound', 'robot.audio', 'robot.joints', 'robot.calibrateServos',
        'system.reboot', 'system.restartRobot', 'robot.shutdown', 'update.status', 'update.check'].includes(method)) return Promise.reject(new Error('此方法不在网页客户端协议白名单中'));
      if (!this.isOpen()) return Promise.reject(new Error('控制通道未连接'));
      const id = this.nextId++;
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => { this.pending.delete(id); reject(new Error(method === 'app.control' ? '控制请求超时，请松开摇杆并检查连接' : `${method} 请求超时`)); }, timeout);
        this.pending.set(id, { resolve, reject, timer });
        try { this.dc.send(JSON.stringify({ jsonrpc: '2.0', id, method, params: params ?? undefined })); }
        catch (error) { clearTimeout(timer); this.pending.delete(id); reject(error); }
      });
    }
    rejectPending() {
      for (const waiting of this.pending.values()) { clearTimeout(waiting.timer); waiting.reject(new Error('视频会话已结束')); }
      this.pending.clear();
    }
    dropPeer(error) {
      this.rejectPending();
      if (error) this.rejectOpen(error);
      const pc = this.pc;
      this.pc = null;
      this.dc = null;
      if (pc) pc.close();
    }
    close() {
      this.epoch++;
      if (this.ws) { this.ws.onclose = null; this.ws.close(); }
      this.ws = null;
      this.dropPeer(new Error('控制连接已关闭'));
    }
  }
  return { ACTIONS, SLOTS, clamp, policyLabel, powerLabels, wifiSignal, rankDevices, settings, padPoint, velocity, coordinatedControl, ManualSender, DuckRTC };
});
