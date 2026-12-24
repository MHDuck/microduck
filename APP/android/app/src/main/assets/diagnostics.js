(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.DuckDiagnostics = api;
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';
  const STALE_MS = 6500;
  const severityOrder = { error: 0, warning: 1, info: 2 };
  function normalize(payload, previous = null) {
    if (!payload || !payload.robot || !payload.media || !Array.isArray(payload.media.diagnostics)) throw new Error('硬件诊断响应格式不完整');
    const robot = payload.robot, media = payload.media;
    const items = new Map();
    function add(item) {
      if (!item || typeof item.code !== 'string' || typeof item.message !== 'string') return;
      const value = { code: item.code, severity: Object.prototype.hasOwnProperty.call(severityOrder, item.severity) ? item.severity : 'info',
        device: typeof item.device === 'string' ? item.device : '硬件', message: item.message };
      if (Number.isInteger(item.servo_id)) value.servo_id = item.servo_id;
      items.set(`${value.device}:${value.code}:${value.servo_id ?? ''}`, value);
    }
    const hardwareStale = Array.isArray(robot.diagnostics) && robot.diagnostics.some(item => item && item.code === 'hardware_stale');
    const robotKnown = robot.available === true && robot.diagnostics_supported === true && Array.isArray(robot.diagnostics) && !hardwareStale;
    const robotItems = robotKnown ? robot.diagnostics : (previous ? previous.robotItems : []).filter(item => item.severity !== 'info');
    for (const item of [...robotItems, ...(Array.isArray(robot.diagnostics) ? robot.diagnostics : []), ...media.diagnostics]) add(item);
    const sourceStale = hardwareStale || !robotKnown && robotItems.length > 0;
    if (!robotKnown && !hardwareStale) add({ code: 'app.robot_unknown', severity: 'info', device: '控制服务',
      message: robot.available !== true ? `硬件状态未知：${robot.error || '控制服务未连接'}` : '当前控制服务未提供硬件诊断，请更新鸭子软件。' });
    const devices = [];
    for (const [key, label] of [['camera', '相机'], ['microphone', '麦克风']]) {
      const device = media[key] || {};
      const present = device.present === true ? '已枚举' : device.present === false ? '未枚举到' : '未知';
      devices.push(`${label}：${present}${typeof device.device === 'string' && device.device ? `（${device.device}）` : ''}`);
      if (device.present !== true && device.present !== false) add({ code: `app.${key}_unknown`, severity: 'info', device: label, message: `${label}枚举状态未知。` });
      if (device.present === false && ![...items.values()].some(item => [key, label].includes(item.device))) add({ code: `app.${key}_missing`, severity: 'warning', device: label, message: `未枚举到${label}设备。` });
    }
    const pipeline = media.pipeline || {};
    if (pipeline.state === 'failed' && ![...items.values()].some(item => item.device === 'media' || item.device === '音视频')) add({ code: 'app.media_failed', severity: 'error', device: '音视频', message: pipeline.error || '音视频服务启动失败。' });
    if (!['running', 'starting', 'failed'].includes(pipeline.state)) add({ code: 'app.media_unknown', severity: 'info', device: '音视频', message: '音视频服务状态未知。' });
    const list = [...items.values()].sort((a, b) => severityOrder[a.severity] - severityOrder[b.severity]);
    return { items: list, robotItems, sourceStale, unknown: !robotKnown || list.some(item => item.severity === 'info'),
      details: `${devices.join('；')}。枚举仅确认设备节点，不能确认物理接线、画面或拾音正常。` };
  }
  class Monitor {
    constructor(fetch, render, now = Date.now) {
      this.fetch = fetch; this.render = render; this.now = now;
      this.host = ''; this.active = false; this.generation = 0; this.pending = null;
      this.data = null; this.updatedAt = null; this.error = ''; this.unsupported = false;
    }
    start(host) {
      if (host !== this.host) { this.data = null; this.updatedAt = null; }
      this.media = null;
      this.host = host; this.active = true; this.generation++;
      this.error = ''; this.unsupported = false; this.paint();
    }
    stop() { this.active = false; this.generation++; this.paint(); }
    // The ESP32 health reply already contains the robot fault list. The
    // board's fixed media description comes from this session's HTTP probe.
    observeHealth(health) {
      if (!this.active || !this.media || this.pending || !Array.isArray(health?.diagnostics)) return;
      const diagnostics = [...health.diagnostics];
      if (health.healthy === false && health.reason)
        diagnostics.push({ code: 'robot_health_unhealthy', device: '控制服务', severity: 'warning', message: health.reason });
      this.data = normalize({ robot: { available: true, diagnostics_supported: true, diagnostics }, media: this.media }, this.data);
      this.updatedAt = this.now(); this.error = ''; this.unsupported = false; this.paint();
    }
    async poll() {
      if (!this.active || this.pending) return;
      const generation = this.generation;
      const task = (async () => {
        try {
          const payload = await this.fetch();
          if (generation !== this.generation) return;
          if (payload && payload.supported === false) {
            this.unsupported = true; this.error = payload.error || '当前鸭子软件不支持硬件诊断，请更新鸭子软件。';
          } else {
            this.data = normalize(payload, this.data); this.updatedAt = this.now(); this.error = ''; this.unsupported = false;
            this.media = payload.media;
          }
        } catch (error) {
          if (generation === this.generation) this.error = error && error.message || '硬件诊断读取失败';
        }
      })();
      this.pending = task;
      try { await task; } finally { if (this.pending === task) this.pending = null; this.paint(); }
    }
    view() {
      const stale = this.data !== null && (!this.active || Boolean(this.error) || this.data.sourceStale || this.now() - this.updatedAt > STALE_MS);
      const items = this.data ? this.data.items : [];
      const faults = items.filter(item => item.severity !== 'info');
      const title = stale ? '数据已过期' : this.unsupported ? '诊断不可用' : !this.data ? '状态未知'
        : faults.length ? `${faults.length} 项异常` : this.data.unknown ? '有项目待确认' : '未发现已知故障';
      const level = stale || this.unsupported || !this.data ? 'unknown' : faults.some(item => item.severity === 'error') ? 'error' : faults.length ? 'warning' : this.data.unknown ? 'unknown' : 'good';
      const age = this.updatedAt === null ? '' : `上次更新 ${Math.max(0, Math.floor((this.now() - this.updatedAt) / 1000))} 秒前`;
      const note = [this.host && `设备 ${this.host}`, age, this.error || (!this.active ? '连接后读取硬件状态。' : !this.data ? '正在读取硬件状态…' : ''),
        stale ? this.data.sourceStale ? '控制硬件数据已过期，保留上次异常；本次未能确认恢复。' : '保留上次结果，不能代表当前状态。' : ''].filter(Boolean).join(' · ');
      return { title, level, note, stale, items, details: this.data ? this.data.details : 'IMU、舵机、电源、相机及麦克风状态尚未确认。' };
    }
    paint() { this.render(this.view()); }
  }
  function render(document, prefixes, view) {
    for (const prefix of prefixes) {
      const card = document.getElementById(prefix);
      card.className = `card hardware-card hardware-${view.level}`;
      document.getElementById(`${prefix}Badge`).textContent = view.title;
      document.getElementById(`${prefix}Note`).textContent = view.note;
      document.getElementById(`${prefix}Details`).textContent = view.details;
      const list = document.getElementById(`${prefix}List`);
      list.replaceChildren();
      for (const item of view.items) {
        const row = document.createElement('li'); row.className = `hardware-item ${item.severity}`;
        const label = document.createElement('strong');
        label.textContent = `${{ error: '故障', warning: '警告', info: '待确认' }[item.severity]} · ${item.device}${item.servo_id === undefined ? '' : ` #${item.servo_id}`}`;
        const message = document.createElement('span'); message.textContent = item.message;
        row.append(label, message); list.append(row);
      }
      list.hidden = view.items.length === 0;
    }
  }
  return { Monitor, normalize, render, STALE_MS };
});
