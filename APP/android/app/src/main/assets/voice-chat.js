(function (root) {
  'use strict';
  const labels = {
    disabled: '已关闭', checking: '正在检查设备绑定…', needs_binding: '请在小智控制台绑定这台设备',
    connecting: '正在连接小智…', ready: '可以对话了', standby: '待机 · 发送时重新连接',
    thinking: '小鸭正在想…', speaking: '正在播报…', error: '连接或对话失败'
  };
  const errors = {
    CODE_EXPIRED: '设备码已隐藏，请重新获取',
    TEXT_UNSUPPORTED: '小智云拒绝了这段文字。请确认服务端支持文本对话。',
    PLAYBACK_FAILED: '扬声器不可用，请检查声卡是否占用', NO_AUDIO: '小智没有返回音频',
    OTA_UNAVAILABLE: '无法检查绑定，请确认鸭子已联网', BUSY: '正在对话，请稍候或打断',
    WS_AUTH: '小智认证失败', TURN_TIMEOUT: '对话超时', DISCONNECTED: '小智连接已断开'
  };

  function mount(doc, rtcRpc) {
    const el = id => doc.getElementById('chat' + id);
    const phone = id => doc.getElementById('phoneChat' + id);
    let connected = false, epoch, active = false, pending = null;
    let status = null, timer, problem = '';
    const ready = () => status?.enabled && ['ready', 'standby'].includes(status.state);
    function paint() {
      const available = connected && active;
      const running = ['thinking', 'speaking'].includes(status?.state);
      const bind = status?.state === 'needs_binding';
      const reason = problem || status?.error;
      el('Status').textContent = reason ? (errors[reason] || reason) : !connected ? '请先连接鸭子，等待控制通道就绪'
        : !status ? (pending ? '正在查询小智状态…' : '请刷新状态') : labels[status.state] || '未知状态';
      el('Toggle').checked = Boolean(status?.enabled);
      el('Toggle').disabled = !available || !status || Boolean(pending);
      el('Query').disabled = !available || Boolean(pending);
      el('Restart').hidden = !bind && status?.state !== 'error';
      el('Restart').textContent = bind ? '已绑定，重新检查' : '重新连接小智';
      el('Restart').disabled = !available || Boolean(pending);
      el('Binding').hidden = !bind;
      el('Code').textContent = bind ? status.activation_code : '';
      el('Body').hidden = !running && !ready() && !(status?.state === 'error' && status.turn);
      el('Reply').textContent = status?.turn?.reply_text || '';
      el('Reply').hidden = !el('Reply').textContent;
      el('Send').disabled = !available || !ready() || Boolean(pending || problem);
      el('Cancel').hidden = !running || !status.turn?.turn_id;
      el('Cancel').disabled = !available || Boolean(pending);
      phone('Status').textContent = '小智 · ' + el('Status').textContent;
      phone('Reply').textContent = available && status?.enabled ? el('Reply').textContent : '';
      phone('Reply').hidden = !phone('Reply').textContent;
      phone('Cancel').hidden = el('Cancel').hidden;
      phone('Cancel').disabled = el('Cancel').disabled;
    }
    function resetView() {
      clearTimeout(timer);
      pending = null;
      status = null;
      problem = '';
    }
    async function request(op, fields = {}, fromSpeech = false) {
      if (pending || !connected || !active) return;
      clearTimeout(timer);
      problem = '';
      // DuckRTC owns the transport, timeout and RPC id. Invalidate just this
      // panel's pending reply if the device or foreground state changes.
      const task = pending = { op };
      paint();
      try {
        const result = await rtcRpc('voice.chat', { op, ...fields });
        if (task !== pending) return;
        if (op === 'submit') {
          if (!fromSpeech && el('Text').value.trim() === fields.text) el('Text').value = '';
          status = { enabled: true, state: result.state, turn: result };
        } else {
          status = result;
        }
      } catch (error) {
        if (task !== pending) return;
        const outdated = error.code === -32601 || (op === 'status' && error.code === -32602);
        if (outdated || error.code === -32603) status = null;
        problem = outdated ? '请同步更新板端 mediad 和 voiced 以支持小智对话'
          : error.code === -32603 ? '小智服务不可用，请检查板端 voiced'
          : error.message || '请求未确认，请重新查询';
      }
      if (task !== pending) return;
      pending = null;
      paint();
      if (status?.enabled && status.state !== 'error') {
        const busy = ['thinking', 'speaking', 'checking', 'connecting'].includes(status.state);
        timer = setTimeout(() => request('status'), busy ? 500 : 5000);
      }
    }
    el('Query').onclick = () => request('status');
    el('Toggle').onchange = () => request(el('Toggle').checked ? 'enable' : 'disable');
    el('Restart').onclick = () => request('restart');
    el('Cancel').onclick = phone('Cancel').onclick = () => {
      if (!el('Cancel').hidden) return request('cancel', { turn_id: status.turn.turn_id });
    };
    function submit(value, fromSpeech) {
      if (!connected || !active) return '小智控制通道未连接，未发送。';
      if (pending && pending.op !== 'status') return '小智正在处理请求，本次未发送。';
      if (problem || !status) return '请先刷新小智状态，本次未发送。';
      if (!status.enabled) return '未匹配口令，小智已关闭，未发送。';
      if (status.state === 'needs_binding') return '请先在小智设置中绑定设备，本次未发送。';
      if (!ready()) return '小智当前不可接收新问题，本次未发送。';
      const text = value.trim();
      if (!text || new TextEncoder().encode(text).length > 1024 ||
          /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\ud800-\udfff]/u.test(text))
        return '请使用 1 到 1024 字节的有效文字，未发送。';
      const turn_id = Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, '0')).join('');
      // A read-only poll may overlap the final ASR result. Its late response
      // is ignored by request's task check. Never displace a write or queue speech.
      if (pending?.op === 'status') pending = null;
      request('submit', { turn_id, text }, fromSpeech);
      return '';
    }
    el('Form').onsubmit = event => {
      event.preventDefault();
      el('Tip').textContent = submit(el('Text').value, false) || '手动输入的文字只用于聊天，不执行动作。';
    };
    function suspend() {
      active = false;
      resetView();
      paint();
    }
    function sync(isOpen, generation, foreground) {
      const changed = connected !== isOpen || epoch !== generation;
      if (!changed && active === foreground) return;
      if (changed) {
        suspend();
        connected = isOpen;
        epoch = generation;
        const transcript = doc.getElementById('phoneTranscript');
        transcript.textContent = '';
        transcript.hidden = true;
        doc.getElementById('phoneSpeechStatus').textContent = '按住，等“正在听”后说一句话。';
        el('Text').value = '';
        el('Tip').textContent = '手动输入的文字只用于聊天，不执行动作。';
      }
      if (!foreground) return suspend();
      active = true;
      if (connected) request('status');
      paint();
    }
    return { sync, suspend, submitSpeech: text => submit(text, true) };
  }
  root.DuckVoiceChat = { mount };
})(typeof window === 'undefined' ? module.exports : window);
