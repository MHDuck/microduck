(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.DuckServos = api;
})(typeof globalThis === 'object' ? globalThis : this, function () {
  'use strict';
  const GROUPS = [
    { name: '左腿', ids: [20, 21, 22, 23, 24] },
    { name: '颈部、头部与嘴巴', ids: [30, 31, 32, 33, 34] },
    { name: '右腿', ids: [10, 11, 12, 13, 14] }
  ];
  const LABELS = ['左髋转向', '左髋侧摆', '左髋俯仰', '左膝', '左踝', '颈部俯仰', '头部俯仰', '头部左右', '头部侧倾', '嘴巴', '右髋转向', '右髋侧摆', '右髋俯仰', '右膝', '右踝'];
  const IDS = GROUPS.flatMap(group => group.ids);
  const RETRY_MS = 500;
  const degrees = radians => radians * 180 / Math.PI;
  const angle = radians => Number.isFinite(radians) ? `${degrees(radians).toFixed(1)}°` : '—';
  const rangeLabel = joint => `${(Math.ceil(degrees(joint.min) * 10 - 1e-8) / 10).toFixed(1)}° ～ ${(Math.floor(degrees(joint.max) * 10 + 1e-8) / 10).toFixed(1)}°`;

  class ServoController {
    constructor({ rpc, changed = () => {}, guard = () => {}, now = Date.now }) {
      this.rpc = rpc; this.changed = changed; this.guard = guard; this.now = now;
      this.epoch = 0; this.connected = false; this.reset();
    }
    reset() {
      this.epoch++; this.token = null; this.seq = 0; this.selected = new Set(); this.targets = new Map();
      this.joints = []; this.available = null; this.active = false; this.fresh = false; this.receivedAt = 0;
      this.blockedReason = ''; this.calibrationMessage = ''; this.leaseMs = 1500;
      this.busy = false; this.calibrating = false; this.pollPending = false; this.message = ''; this.lastPoll = 0;
      this.observed = []; this.observedAt = 0; this.observedTime = null;
    }
    get locked() { return this.busy || !!this.token || this.active; }
    get live() { return this.connected && this.fresh && this.receivedAt > 0 && this.now() - this.receivedAt < 1800; }
    observe(state) {
      if (!this.connected || !state || !Number.isFinite(state.t) || state.t === this.observedTime) return;
      this.observedTime = state.t; this.observedAt = this.now();
      this.observed = Array.isArray(state.joints) && state.joints.length === 15 ? state.joints : [];
      this.changed();
    }
    async call(params) {
      const retryable = !!params.token && (params.op !== 'release' || params.id !== undefined);
      for (let attempt = 0; ; attempt++) {
        const sent = this.now();
        let result;
        try {
          result = await this.rpc('robot.joints', params, retryable ? RETRY_MS : 1400);
        } catch (error) {
          if (!retryable || error.code != null || attempt >= 2 || params.token !== this.token || params.seq !== this.seq
              || sent + RETRY_MS >= this.receivedAt + this.leaseMs) throw error;
          this.message = '控制回包中断，正在重试…'; this.changed();
          await new Promise(resolve => setTimeout(resolve, Math.max(0, sent + RETRY_MS - this.now())));
          if (params.token !== this.token || params.seq !== this.seq || this.now() >= this.receivedAt + this.leaseMs) throw error;
          continue;
        }
        if (!result || result.accepted !== true) {
          throw Object.assign(new Error(result?.reason || '板端未确认舵机操作'), { active: result?.active });
        }
        return result;
      }
    }
    accept(value) {
      const joints = value.joints;
      if (!Array.isArray(joints) || joints.length !== 15 || !IDS.every((id, index) => joints.some(joint => joint.id === id && joint.index === index && Number.isFinite(joint.min) && Number.isFinite(joint.max) && joint.min <= joint.max))) {
        throw new Error('舵机映射或限位数据不完整，请更新板端运行时');
      }
      this.joints = IDS.map(id => joints.find(joint => joint.id === id));
      this.available = true; this.active = value.active === true; this.fresh = value.fresh === true;
      this.blockedReason = value.blocked_reason || '';
      this.receivedAt = this.now();
      if (value.lease_ms > 0) this.leaseMs = value.lease_ms;
      if (value.error) this.message = String(value.error);
    }
    connect(deferStatus = false) { this.reset(); this.connected = true; this.changed(); this.tick(deferStatus); }
    disconnect() { this.release(); this.connected = false; this.reset(); this.changed(); }
    async tick(deferStatus = false) {
      this.changed();
      if (deferStatus && !this.locked) return;
      if (!this.connected || this.available === false || this.pollPending || this.busy) return;
      if (this.lastPoll && this.now() - this.lastPoll < (this.token ? 400 : 1000)) { this.changed(); return; }
      const epoch = this.epoch, token = this.token, seq = token ? ++this.seq : null;
      this.pollPending = true; this.lastPoll = this.now();
      try {
        const value = await this.call(token ? { op: 'keepalive', token, seq } : { op: 'status' });
        if (epoch !== this.epoch || token !== this.token || (token && seq !== this.seq)) return;
        this.accept(value);
        if (token && !this.active) this.release(value.error || '板端已结束舵机调节');
        else if (this.message === '控制回包中断，正在重试…') this.message = '';
      } catch (error) {
        if (epoch !== this.epoch || token !== this.token || (token && seq !== this.seq)) return;
        this.fresh = false;
        if (error.code === -32601) { this.available = false; this.message = '当前板端尚不支持全部舵机调节，请安装随 APK 提供的板端运行时更新。'; }
        else { this.message = error.message; if (token) this.release(`舵机调节已停止：${error.message}`); }
      } finally { if (epoch === this.epoch) this.pollPending = false; this.changed(); }
    }
    joint(id) { return this.joints.find(joint => joint.id === id); }
    async select(id, checked) {
      if (this.busy || !this.connected || !IDS.includes(id)) throw new Error('请等待舵机状态就绪');
      if (!checked) {
        this.selected.delete(id); this.targets.delete(id);
        if (!this.token) { this.changed(); return; }
        if (!this.selected.size) return this.release();
        return this.mutate({ op: 'release', id });
      }
      if (this.available !== true || !this.joint(id)) throw new Error('舵机映射尚未就绪，请刷新后再勾选');
      this.guard();
      if (this.active && !this.token) throw new Error('其它控制端正在调节舵机，请等待其退出');
      if (!this.token && this.blockedReason) throw new Error(this.blockedReason);
      const epoch = this.epoch;
      this.busy = true; this.changed();
      try {
        if (!this.token) {
          const value = await this.call({ op: 'begin' });
          if (epoch !== this.epoch) {
            if (value.token) this.call({ op: 'release', token: value.token, seq: 1 }).catch(() => {});
            return;
          }
          if (!value.token || !value.active) throw new Error('板端未建立舵机调节会话');
          this.token = value.token; this.seq = 0;
          this.accept(value);
        }
        this.selected.add(id);
        const position = this.joint(id).position;
        this.targets.set(id, this.live && Number.isFinite(position) ? degrees(position).toFixed(1) : '');
        this.message = '已解锁编辑，尚未发送目标。点击对应舵机的“应用”才会转动。';
      } catch (error) { if (epoch === this.epoch) this.release(error.message); throw error; }
      finally { if (epoch === this.epoch) this.busy = false; this.changed(); }
    }
    edit(id, value) {
      if (!this.selected.has(id) || !this.token || this.busy) return;
      this.targets.set(id, String(value)); this.changed();
    }
    async apply(id) {
      if (!this.selected.has(id) || !this.token || this.busy) throw new Error('请先勾选要调节的舵机');
      this.guard();
      const text = this.targets.get(id), value = text && text.trim() !== '' ? Number(text) : NaN;
      if (!Number.isFinite(value) || value < -180 || value > 180) throw new Error('请输入 −180°～180° 内的角度');
      const joint = this.joint(id), radians = value * Math.PI / 180;
      if (radians < joint.min - 1e-9 || radians > joint.max + 1e-9) throw new Error(`该舵机机械范围为 ${rangeLabel(joint)}，请修改目标角度`);
      await this.mutate({ op: 'set', id, radians });
    }
    async mutate(params) {
      const epoch = this.epoch, token = this.token;
      this.busy = true; this.changed();
      try {
        const result = await this.call({ ...params, token, seq: ++this.seq });
        if (epoch !== this.epoch || token !== this.token) return;
        this.accept(result);
        if (params.op === 'set') this.message = this.live ? '目标已提交，实际位置请查看“实时角度”。' : '目标已提交，暂未收到实测角度。';
        else this.message = '已取消该舵机调节，正在确认卸力。';
      } catch (error) {
        if (epoch !== this.epoch) return;
        if (params.op === 'set' && error.active === true) this.message = error.message;
        else this.release(error.message);
        throw error;
      }
      finally { if (epoch === this.epoch) this.busy = false; this.changed(); }
    }
    async calibrate(confirmPose) {
      if (!this.live || this.locked) throw new Error('请退出舵机调节并等待读数更新，再校零');
      this.guard();
      if (this.blockedReason) throw new Error(this.blockedReason);
      if (!confirmPose()) return;
      const epoch = ++this.epoch;
      this.pollPending = false; this.calibrating = true; this.busy = true;
      this.calibrationMessage = '正在校零，请托住鸭子并保持姿势不动…';
      this.changed();
      try {
        const result = await this.rpc('robot.calibrateServos', null, 12000);
        if (epoch !== this.epoch) return;
        if (result?.accepted !== true) throw new Error(result?.reason || '板端未确认校零结果');
        const count = Number.isInteger(result.count) ? result.count : IDS.length;
        const skipped = result.skipped_ids?.length ? ' 跳过 ID ' + result.skipped_ids.join('、') : '';
        this.calibrationMessage = count + ' 颗舵机校零完成，保持卸力。' + skipped;
      } catch (error) {
        if (epoch !== this.epoch) return;
        this.calibrationMessage = error.code === -32601 ? '请先更新板端 robotd 和 mediad，再使用一键校零。' : `校零未确认完成：${error.message}。请保持卸力并核对实时角度。`;
        throw new Error(this.calibrationMessage);
      } finally {
        if (epoch === this.epoch) {
          this.calibrating = false; this.busy = false; this.fresh = false; this.lastPoll = 0;
          this.tick();
        }
      }
    }
    release(message = '') {
      if (this.calibrating) return Promise.resolve();
      const token = this.token, seq = ++this.seq;
      this.epoch++; this.token = null; this.active = false; this.busy = false; this.pollPending = false;
      this.selected.clear(); this.targets.clear(); this.message = message; this.lastPoll = 0;
      this.changed();
      if (token) return this.call({ op: 'release', token, seq }).catch(() => { /* Board lease also unloads on lost transport. */ });
      return Promise.resolve();
    }
  }

  function mount({ container, status, exit, refresh, calibrate, calibrationStatus, rpc, guard, changed, error, isSe9 = () => false }) {
    const rows = new Map();
    const controller = new ServoController({ rpc, guard, changed: () => { render(); changed(); } });
    const invoke = task => Promise.resolve().then(task).catch(value => error(value.message)).finally(render);
    for (const group of GROUPS) {
      const section = document.createElement('section'); section.className = 'servo-group';
      const heading = document.createElement('h3'); heading.textContent = `${group.name} · ${group.ids[0]}–${group.ids.at(-1)}`; section.append(heading);
      heading.className = 'standard-only';
      const compact = document.createElement('h3'); compact.className = 'se9-only';
      compact.textContent = ({20:'左髋 · 20–22',30:'头部与嘴巴 · 31、32、34',10:'右髋 · 10–12'})[group.ids[0]];
      section.append(compact);
      for (const id of group.ids) {
        const label = LABELS[IDS.indexOf(id)];
        const row = document.createElement('div'); row.className = 'servo-row'; row.dataset.servoId = id;
        if (![20,21,22,31,32,34,10,11,12].includes(id)) row.classList.add('standard-only');
        row.innerHTML = `<div class="servo-heading"><strong>${label} <small>ID ${id}</small></strong><label class="servo-unlock"><input id="servo-check-${id}" type="checkbox" aria-label="解锁${label}"> 解锁调节</label></div><div class="servo-reading">实时角度 <output id="servo-live-${id}">—</output><span id="servo-power-${id}"></span></div><input id="servo-range-${id}" type="range" min="-180" max="180" step="0.1" value="0" disabled aria-label="${label}目标角度"><div class="servo-scale"><span>−180°</span><span>0°</span><span>180°</span></div><div class="servo-target"><label for="servo-number-${id}">目标角度</label><input id="servo-number-${id}" type="number" min="-180" max="180" step="0.1" inputmode="decimal" placeholder="°" disabled aria-label="${label}目标角度输入"><span>°</span><button id="servo-apply-${id}" class="secondary" disabled>应用</button></div><p class="servo-limit" id="servo-limit-${id}">机械范围：等待板端读取</p>`;
        const find = name => row.querySelector(`#servo-${name}-${id}`);
        const elements = Object.fromEntries(['check', 'live', 'power', 'range', 'number', 'apply', 'limit'].map(name => [name, find(name)]));
        elements.check.onchange = () => invoke(() => controller.select(id, elements.check.checked));
        elements.range.oninput = () => controller.edit(id, elements.range.value);
        elements.number.oninput = () => controller.edit(id, elements.number.value);
        elements.number.onkeydown = event => { if (event.key === 'Enter') { event.preventDefault(); invoke(() => controller.apply(id)); } };
        elements.apply.onclick = () => invoke(() => controller.apply(id));
        rows.set(id, elements); section.append(row);
      }
      container.append(section);
    }
    function render() {
      if (!rows.size) return;
      status.textContent = !controller.connected ? '连接后显示实时角度。' : controller.blockedReason || controller.message || (controller.available === null ? '正在读取舵机状态…' : controller.live ? '托稳鸭子后，可勾选要调节的舵机。' : '暂未收到实测角度，可解锁舵机并输入目标。');
      exit.disabled = controller.calibrating || (!controller.token && !controller.busy);
      refresh.disabled = !controller.connected || controller.busy;
      calibrate.disabled = !controller.live || controller.locked || Boolean(controller.blockedReason);
      calibrationStatus.textContent = controller.calibrationMessage || (!controller.connected ? '连接后可校零。' : controller.blockedReason);
      for (const [id, row] of rows) {
        const joint = controller.joint(id), selected = controller.selected.has(id);
        row.check.checked = selected;
        row.check.disabled = isSe9() || !controller.connected || controller.available !== true || controller.busy || (!controller.token && (controller.active || Boolean(controller.blockedReason)));
        const observed = controller.connected && controller.now() - controller.observedAt < 1800;
        row.live.textContent = controller.live ? angle(joint?.position) : observed && controller.available !== true ? angle(controller.observed[IDS.indexOf(id)]) : '—';
        row.power.textContent = !controller.live ? '' : joint?.enabled ? '已上力' : '未调节';
        row.range.disabled = row.number.disabled = row.apply.disabled = !selected || !controller.token || controller.busy;
        const target = controller.targets.get(id);
        if (document.activeElement !== row.number) row.number.value = target === undefined ? '' : target;
        if (target !== undefined && target.trim() && Number.isFinite(Number(target))) row.range.value = target;
        else if (!selected) row.range.value = controller.live && Number.isFinite(joint?.position) ? degrees(joint.position) : 0;
        row.limit.textContent = joint ? `机械范围 ${rangeLabel(joint)}${id === 34 ? ' · 独立嘴部舵机' : ''}` : '机械范围：等待板端读取';
      }
    }
    exit.onclick = () => invoke(() => controller.release('已退出调节并请求卸力，重新勾选后才可编辑。'));
    refresh.onclick = () => {
      if (controller.available === false) controller.available = null;
      controller.lastPoll = 0; controller.tick();
    };
    calibrate.onclick = () => invoke(() => controller.calibrate(() => window.confirm(
      isSe9() ? '确认已卸力并托稳 SE 九轴？左 22、右 12 号髋俯仰要放在低蹲工装零位。其余活动关节摆正，嘴闭合。确认后会写入在线舵机零位，请保持不动。'
        : '确认已卸力并摆到官方零位？腿伸直、脚板垂直、脖子竖直、头平视、嘴闭上。请托稳并保持不动，直到 APP 提示完成。确认后会保存 15 颗舵机的新零位。'
    )));
    render();
    return controller;
  }
  return { IDS, GROUPS, degrees, angle, ServoController, mount };
});
