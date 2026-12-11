(function (root) {
  'use strict';
  const RELEASES_URL = 'https://gitee.com/offerexe/microduck_rust/releases';
  const phases = { idle: '空闲', preflight: '检查升级条件', checking: '检查版本', downloading: '下载升级包', verifying: '验证签名', extracting: '解压升级包', running_pre_hook: '安装依赖', swapping: '切换版本', running_post_hook: '安装服务', applying: '重启应用服务', health_gate: '检查运行状态', committing: '保存升级结果', rolling_back: '恢复上一版本' };
  const message = error => error && error.message || String(error);
  const disconnectedText = '连接鸭子的 Wi-Fi 或蓝牙后检查更新。';
  const hardwareText = revision => revision === 2 ? 'V2' : 'V1';
  function statusOf(value) {
    const list = Array.isArray(value) ? value : value && value.value;
    const status = Array.isArray(list) ? list.find(item => item.component === 'daemon') : value;
    if (!status || status.component !== 'daemon' || typeof status.phase !== 'string') throw new Error('板端未返回有效的升级状态');
    return status;
  }
  function outcomeText(result) {
    switch (result && result.outcome) {
      case 'applied': return `升级完成，当前版本 ${result.to}。请重新连接局域网控制。`;
      case 'already_current': return `当前已是 ${result.version}，无需重复安装。`;
      case 'rolled_back': return `升级未通过检查，已回退到 ${result.reverted_to || '未知版本'}：${result.reason || ''}`;
      case 'stuck': return `升级失败且无法回退：${result.reason || '请检查板端状态'}`;
      default: throw new Error('未收到明确的升级结果，请重新查询状态');
    }
  }
  class Controller {
    constructor({ rpc, prepare, changed = () => {} }) {
      this.rpc = rpc; this.prepare = prepare; this.changed = changed;
      this.device = ''; this.transport = null; this.epoch = 0;
      this.busy = false; this.applying = false; this.candidate = null; this.installed = null;
      this.hardwareRevision = 1;
      this.notes = ''; this.text = disconnectedText; this.percent = null;
    }
    connection(device, transport) {
      if (device === this.device && transport === this.transport) return;
      const different = device !== this.device;
      this.epoch++; this.device = device; this.transport = transport;
      this.candidate = null; this.notes = ''; this.percent = null;
      if (different) {
        this.hardwareRevision = 1;
        this.installed = null;
      }
      const pending = this.applying;
      this.busy = false; this.applying = false;
      this.text = pending ? '连接已变化，升级可能仍在继续。点击检查更新查询结果。'
        : transport ? '点击检查更新，读取当前版本和更新内容。' : disconnectedText;
      this.changed();
    }
    get canInstall() { return this.transport === 'ble'; }
    valid(epoch) { return epoch === this.epoch && this.transport !== null; }
    async check() {
      if (!this.transport || this.busy) return;
      const epoch = this.epoch;
      this.busy = true; this.candidate = null; this.notes = ''; this.percent = null;
      this.text = '正在读取升级状态…'; this.changed();
      try {
        const status = statusOf(await this.rpc('update.status', {}));
        if (!this.valid(epoch)) return;
        this.installed = status.installed;
        this.hardwareRevision = status.hardware_revision === 2 ? 2 : 1;
        if (status.phase !== 'idle') {
          this.text = `升级正在进行：${phases[status.phase] || status.phase}。稍后再次查询。`;
          return;
        }
        const last = status.last_attempt;
        const previous = last ? `最近一次：${last.outcome.kind === 'success' ? '成功' : last.outcome.kind === 'rolled_back' ? '已回退' : '未完成'}${last.outcome.reason ? '（' + last.outcome.reason + '）' : ''}。\n` : '';
        this.text = `${previous}正在查询可用版本…`; this.changed();
        if (!this.valid(epoch)) return;
        const check = await this.rpc('update.check', { component: 'daemon' });
        if (!this.valid(epoch)) return;
        if (check.state === 'available' && typeof check.candidate === 'string') {
          this.candidate = check.candidate;
          this.notes = typeof check.changelog === 'string' && check.changelog.trim() ? check.changelog : '此版本未填写更新内容。';
          const installHint = this.canInstall ? '' : ' 连接蓝牙后可安装。';
          this.text = `${previous}发现新版本 ${check.candidate}${check.mandatory ? '（当前版本已低于最低支持版本）' : ''}。${installHint}`;
        } else if (check.state === 'up_to_date') {
          this.installed = check.installed; this.text = `${previous}当前已是最新版本。`;
        } else if (check.state === 'incompatible') {
          this.text = `${previous}新版本 ${check.candidate} 不适用于当前设备：${check.reason}`;
        } else throw new Error('板端返回了无法识别的版本信息');
      } catch (error) {
        if (this.valid(epoch)) this.text = this.transport === 'lan' && error?.code === -32601
          ? '当前板端需要通过蓝牙查询更新。'
          : `检查更新失败（${this.canInstall ? '蓝牙' : 'Wi-Fi'}）：${message(error)}`;
      } finally {
        if (this.valid(epoch)) { this.busy = false; this.changed(); }
      }
    }
    async apply(expected) {
      if (!this.canInstall || this.busy || !expected || expected !== this.candidate) return;
      const epoch = this.epoch;
      this.busy = true; this.applying = true; this.percent = null;
      this.text = `准备安装 ${expected}…`; this.changed();
      let submitted = false;
      try {
        // The UART or release may have changed while the confirmation dialog was open.
        const status = statusOf(await this.rpc('update.status', {}));
        if (!this.valid(epoch)) return;
        this.hardwareRevision = status.hardware_revision === 2 ? 2 : 1;
        if (status.phase !== 'idle') throw new Error('板端正在升级，请先查询结果');
        const check = await this.rpc('update.check', { component: 'daemon' });
        if (!this.valid(epoch)) return;
        if (check.state === 'incompatible') throw new Error(check.reason || '此版本不适用于当前硬件');
        if (check.state !== 'available' || check.candidate !== expected) throw new Error('可用版本已变化，请重新检查更新并确认');
        await this.prepare();
        if (!this.valid(epoch)) return;
        submitted = true;
        const result = await this.rpc('update.apply', { component: 'daemon', target: { exact: expected }, options: {} }, 3605000);
        if (!this.valid(epoch)) return;
        this.text = outcomeText(result);
        if (result.outcome === 'applied') this.installed = result.to;
        if (result.outcome === 'already_current') this.installed = result.version;
        if (result.outcome === 'rolled_back') this.installed = result.reverted_to;
      } catch (error) {
        if (this.valid(epoch)) this.text = submitted
          ? `升级未确认成功：${message(error)}。点击检查更新查询结果；不会自动重试。`
          : `尚未提交升级：${message(error)}`;
      } finally {
        if (this.valid(epoch)) { this.busy = false; this.applying = false; this.candidate = null; this.percent = null; this.changed(); }
      }
    }
    progress(value) {
      if (!this.applying || !this.canInstall || !value || value.component !== 'daemon') return;
      this.percent = Number.isFinite(value.percent) ? Math.max(0, Math.min(100, value.percent)) : null;
      this.text = `${phases[value.phase] || '正在升级'}${this.percent === null ? '' : ' ' + this.percent + '%'}${value.detail ? '\n' + value.detail : ''}`;
      this.changed();
    }
  }
  root.DuckUpdate = { Controller, RELEASES_URL, outcomeText, statusOf, hardwareText };
  if (typeof module !== 'undefined') module.exports = root.DuckUpdate;
})(typeof window === 'undefined' ? globalThis : window);
