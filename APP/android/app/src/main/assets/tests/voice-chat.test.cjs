'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { DuckVoiceChat } = require('../voice-chat.js');

function setup(rtc) {
  const nodes = {}, sockets = [], calls = [];
  const doc = { getElementById(id) { return nodes[id] ||= { value: '' }; } };
  global.WebSocket = class {
    constructor(url) { this.url = url; sockets.push(this); this.sent = []; }
    open() { this.readyState = 1; this.onopen(); }
    send(s) { this.sent.push(JSON.parse(s)); }
    close() { this.readyState = 3; this.onclose(); }
    reply(result) { this.onmessage({ data: JSON.stringify({ jsonrpc: '2.0', id: this.sent.at(-1).id, result }) }); }
  };
  const app = DuckVoiceChat.mount(doc, async (method, args) => {
    calls.push(method);
    return { session: args.session, text: '向前走' };
  }, () => 'zh', rtc);
  app.connect('192.168.1.10', 1, true);
  nodes.chatKey.value = '0123456789abcdef';
  nodes.chatKey.oninput();
  nodes.chatQuery.onclick();
  const sock = sockets[0];
  sock.open();
  return { nodes, sock, app, calls, sockets };
}

test('the existing WebRTC transport uses the same method without a second submit', async t => {
  const rpc = [];
  const { nodes, sock, app, sockets } = setup(async (method, params) => {
    rpc.push({ method, params });
    return { state: 'ready', enabled: true };
  });
  t.after(() => app.suspend());
  sock.reply({ state: 'disabled', enabled: false });
  nodes.chatRoute.value = 'rtc';
  nodes.chatRoute.onchange();
  nodes.chatQuery.onclick();
  await Promise.resolve();
  nodes.chatText.value = '你好';
  nodes.chatForm.onsubmit({ preventDefault() {} });
  assert.deepEqual(rpc.map(r => r.method), ['voice.chat', 'voice.chat']);
  assert.deepEqual(rpc.map(r => r.params.op), ['status', 'submit']);
  assert.equal(sockets.length, 1);
  assert.equal(sock.sent.length, 1);
});

test('first activation, recheck, no credentials on a switched device', t => {
  const { nodes, sock, app } = setup();
  t.after(() => app.suspend());
  assert.equal(sock.url, 'ws://192.168.1.10:8082/api/voice');
  assert.equal(sock.sent[0].params.op, 'status');
  sock.reply({ state: 'disabled', enabled: false });
  nodes.chatToggle.checked = true;
  nodes.chatToggle.onchange();
  assert.equal(sock.sent.at(-1).params.op, 'enable');
  sock.reply({ state: 'needs_binding', enabled: true, activation_code: '001234' });
  assert.equal(nodes.chatCode.textContent, '001234');
  assert.equal(nodes.chatBody.hidden, true);
  nodes.chatRestart.onclick();
  assert.equal(sock.sent.at(-1).params.op, 'restart');
  sock.reply({ state: 'ready', enabled: true });
  assert.equal(nodes.chatCode.textContent, '');
  assert.equal(nodes.chatBinding.hidden, true);
  app.connect('192.168.1.11', 2, true);
  assert.equal(nodes.chatKey.value, '');
  sock.reply({ state: 'needs_binding', enabled: true, activation_code: '001234' });
  assert.equal(nodes.chatCode.textContent, '');
});

test('phone dictation can only fill a draft, never issue movement; no replay on resume', async t => {
  const { nodes, sock, app, calls, sockets } = setup();
  t.after(() => app.suspend());
  sock.reply({ state: 'ready', enabled: true });
  await nodes.chatDictate.onclick();
  assert.deepEqual(calls, ['phoneSpeechStart']);
  assert.equal(nodes.chatText.value, '向前走');
  assert.equal(sock.sent.length, 1);
  nodes.chatForm.onsubmit({ preventDefault() {} });
  const submit = sock.sent[1];
  assert.equal(submit.method, 'voice.chat');
  assert.equal(submit.params.text, '向前走');
  assert.equal(submit.params.op, 'submit');
  const turn = { state: 'thinking', turn_id: submit.params.turn_id };
  sock.reply(turn);
  assert.equal(nodes.chatCancel.hidden, false);
  nodes.chatCancel.onclick();
  assert.equal(sock.sent[2].params.turn_id, turn.turn_id);
  assert.equal(sock.sent[2].params.op, 'cancel');
  app.suspend();
  app.connect('192.168.1.10', 1, true);
  sockets[1].open();
  assert.deepEqual(sockets[1].sent.map(r => r.params.op), ['status']);
  sockets[1].reply({ enabled: true, state: 'error', error: 'TEXT_UNSUPPORTED' });
  assert.match(nodes.chatStatus.textContent, /拒绝/);
  nodes.chatToggle.checked = false;
  nodes.chatToggle.onchange();
  assert.equal(sockets[1].sent.at(-1).params.op, 'disable');
});
