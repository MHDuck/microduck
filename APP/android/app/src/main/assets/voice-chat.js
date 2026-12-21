(function (root) {
  'use strict';
  const labels = {
    disabled: '已关闭', checking: '正在检查设备绑定…', needs_binding: '请在小智控制台绑定这台设备',
    connecting: '正在连接小智…', ready: '可以对话了', standby: '待机 · 发送时重新连接',
    thinking: '小鸭正在想…', speaking: '正在播报…', error: '连接或对话失败'
  };
  const errors = {
    ACCESS_DENIED: '本机对话密钥不正确', CODE_EXPIRED: '设备码已隐藏，请重新获取',
    TEXT_UNSUPPORTED: '小智云拒绝了这段文字。请确认服务端支持文本对话。',
    PLAYBACK_FAILED: '扬声器不可用，请检查声卡是否占用', NO_AUDIO: '小智没有返回音频',
    OTA_UNAVAILABLE: '无法检查绑定，请确认鸭子已联网', BUSY: '正在对话，请稍候或打断',
    WS_AUTH: '小智认证失败', TURN_TIMEOUT: '对话超时', DISCONNECTED: '小智连接已断开'
  };

  function mount(doc, native, language, rtcRpc) {
    const el = id => doc.getElementById('chat' + id);
    let host = '', epoch, active = false, ws = null, sequence = 0, pending = null;
    let status = null, timer, recording = null, problem = '';
    const key = () => el('Key').value.trim();
    const ready = () => ['ready', 'standby'].includes(status?.state);
    function paint() {
      const available = Boolean(host && active && key().length >= 16);
      const running = ['thinking', 'speaking'].includes(status?.state);
      const bind = status?.state === 'needs_binding';
      const reason = problem || status?.error;
      el('Status').textContent = reason ? (errors[reason] || reason) : !host ? '请先连接鸭子'
        : !status ? '输入对话密钥后点查询' : labels[status.state] || '未知状态';
      el('Key').disabled = !host || Boolean(pending);
      el('Route').disabled = Boolean(pending);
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
      el('Send').disabled = !available || !ready() || Boolean(pending || recording);
      el('Cancel').hidden = !running;
      el('Cancel').disabled = Boolean(pending);
      el('Dictate').disabled = !ready() || !available;
      el('Dictate').textContent = recording ? '结束听写' : '手机听写';
    }
    function close() {
      clearTimeout(timer);
      const current = ws;
      ws = null;
      pending = null;
      status = null;
      if (current) current.close();
    }
    function failure() {
      close();
      problem = '小智通道未连接，请检查板端 voiced 后重新查询。未自动重发。';
      paint();
    }
    function receive(msg) {
      if (!pending) return;
      if (msg.jsonrpc !== '2.0' || msg.id !== pending.id) return;
      const operation = pending.op;
      pending = null;
      clearTimeout(timer);
      if (msg.error) {
        problem = msg.error.message;
        if (msg.error.code === 14) close();
      } else if (msg.result && labels[msg.result.state]) {
        if (operation === 'submit') {
          el('Text').value = '';
          status = { enabled: true, state: msg.result.state, turn: msg.result };
        } else status = msg.result;
      } else { failure(); return; }
      if (!ready()) stopDictation();
      paint();
      if (status?.enabled && status.state !== 'error') {
        timer = setTimeout(() => request('status'), ['thinking','speaking','checking','connecting'].includes(status.state) ? 500 : 5000);
      }
    }
    function request(op, fields = {}) {
      if (pending || !host || !active || key().length < 16) return;
      clearTimeout(timer);
      problem = '';
      const id = ++sequence;
      pending = { id, op };
      paint();
      const params = { op, key: key(), ...fields };
      timer = setTimeout(failure, 5000);
      try {
        // Explicit transport choice. Never replay a timed-out submit on another path.
        if (el('Route').value === 'rtc') {
          rtcRpc('voice.chat', params).then(
            result => receive({ jsonrpc: '2.0', id, result }),
            error => receive({ jsonrpc: '2.0', id, error })
          );
          return;
        }
        const json = JSON.stringify({ jsonrpc: '2.0', id, method: 'voice.chat', params });
        if (ws && ws.readyState === 1) { ws.send(json); return; }
        const channel = ws = new WebSocket('ws://' + host + ':8082/api/voice');
        channel.onopen = () => { if (ws === channel && pending?.id === id) channel.send(json); };
        channel.onerror = channel.onclose = () => {
          if (ws !== channel) return;
          if (!pending && status?.enabled === false) ws = null;
          else failure();
        };
        channel.onmessage = event => {
          if (ws !== channel || !pending) return;
          let msg;
          try { msg = JSON.parse(event.data); } catch { failure(); return; }
          receive(msg);
        };
      } catch { failure(); }
    }
    function stopDictation() {
      if (!recording) return;
      const session = recording;
      recording = null;
      native('phoneSpeechCancel', { session }, 5000).catch(() => {});
      paint();
    }
    el('Dictate').onclick = async () => {
      if (recording) {
        const session = recording;
        try { await native('phoneSpeechFinish', { session }, 5000); }
        catch { if (recording === session) stopDictation(); }
        return;
      }
      if (!ready() || !active) return;
      const session = recording = 'chat-' + (++sequence);
      el('Tip').textContent = '请说话，说完点结束听写。';
      paint();
      try {
        const result = await native('phoneSpeechStart', { session, language: language() }, 120000);
        if (recording !== session || !active || result?.session !== session) return;
        if (result.text?.trim()) el('Text').value = result.text.trim();
        el('Tip').textContent = result.text?.trim() ? '请核对文字，再点发送。' : '没听清，请再试一次。';
      } catch (e) { if (recording === session) el('Tip').textContent = e.message; }
      finally { if (recording === session) { recording = null; paint(); } }
    };
    el('Route').onchange = () => { close(); stopDictation(); problem = ''; paint(); };
    el('Key').oninput = () => { close(); stopDictation(); problem = ''; paint(); };
    el('Query').onclick = () => request('status');
    el('Toggle').onchange = () => request(el('Toggle').checked ? 'enable' : 'disable');
    el('Restart').onclick = () => request('restart');
    el('Cancel').onclick = () => request('cancel', { turn_id: status.turn.turn_id });
    el('Form').onsubmit = event => {
      event.preventDefault();
      const text = el('Text').value.trim();
      if (!ready() || recording || pending) return;
      if (!text || new TextEncoder().encode(text).length > 1024) {
        el('Tip').textContent = '请输入 1 到 1024 字节的文字。'; return;
      }
      const turn_id = Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, '0')).join('');
      request('submit', { turn_id, text });
    };
    function suspend() {
      active = false;
      close();
      stopDictation();
      paint();
    }
    function connect(next, generation, foreground) {
      const changed = host !== next || epoch !== generation;
      if (!changed && active === foreground) return;
      if (changed) {
        suspend();
        host = next;
        epoch = generation;
        problem = '';
        el('Text').value = el('Key').value = '';
      }
      if (active && !foreground) return suspend();
      if (!active && foreground) {
        active = true;
        if (host && key()) request('status');
      }
      if (changed || foreground) paint();
    }
    return { connect, suspend, stopDictation };
  }
  root.DuckVoiceChat = { mount };
})(typeof window === 'undefined' ? module.exports : window);
