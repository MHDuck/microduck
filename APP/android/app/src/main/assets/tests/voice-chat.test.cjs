'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { DuckVoiceChat } = require('../voice-chat.js');
const { DuckRTC } = require('../duck-core.js');

function setup(t) {
  const nodes = {}, sockets = [], sent = [];
  const doc = { getElementById(id) { return nodes[id] ||= { value: '' }; } };
  class Signalling {
    constructor(url) { sockets.push(url); }
    close() {}
  }
  const rtc = new DuckRTC({}, { WebSocket: Signalling, RTCPeerConnection: class { close() {} } });
  rtc.connect('192.168.1.10');
  rtc.createPeer();
  const dc = { label: 'control', readyState: 'open', send(raw) { sent.push(JSON.parse(raw)); } };
  rtc.pc.ondatachannel({ channel: dc });
  const reply = async (result, id = sent.at(-1).id, error) => {
    dc.onmessage({ data: JSON.stringify({ jsonrpc: '2.0', id, result, error }) });
    await Promise.resolve();
  };
  const app = DuckVoiceChat.mount(doc, (method, params) => rtc.rpc(method, params));
  t.after(() => {
    app.suspend();
    rtc.close();
    assert.ok(sent.every(r => !('key' in r.params)));
    assert.deepEqual(sockets, ['ws://192.168.1.10:8443']);
  });
  app.sync(false, 1, true);
  assert.equal(nodes.chatQuery.disabled, true);
  assert.equal(sent.length, 0);
  app.sync(rtc.isOpen(), 1, true);
  app.sync(rtc.isOpen(), 1, true);
  assert.deepEqual(sent.map(r => r.params), [{ op: 'status' }]);
  return { nodes, sent, app, rtc, reply };
}

test('chat and health share one control channel and resolve out of order by RPC id', async t => {
  const { nodes, sent, rtc, reply } = setup(t);
  const health = rtc.rpc('robot.health');
  assert.deepEqual(sent.map(r => r.method), ['voice.chat', 'robot.health']);
  assert.notEqual(sent[0].id, sent[1].id);
  assert.deepEqual(sent[1].params, {});
  await reply({ ok: true }, sent[1].id);
  assert.deepEqual(await health, { ok: true });
  assert.equal(nodes.chatQuery.disabled, true);
  await reply({ state: 'ready', enabled: true }, sent[0].id);
  assert.equal(nodes.chatSend.disabled, false);
  assert.equal(rtc.pending.size, 0);
});

test('first activation, recheck, and a fresh status query when changing devices', async t => {
  const { nodes, sent, app, reply } = setup(t);
  assert.equal(sent[0].params.op, 'status');
  await reply({ state: 'disabled', enabled: false });
  nodes.chatToggle.checked = true;
  nodes.chatToggle.onchange();
  assert.equal(sent.at(-1).params.op, 'enable');
  await reply({ state: 'needs_binding', enabled: true, activation_code: '001234' });
  assert.equal(nodes.chatCode.textContent, '001234');
  assert.equal(nodes.chatBody.hidden, true);
  nodes.chatRestart.onclick();
  assert.equal(sent.at(-1).params.op, 'restart');
  await reply({ state: 'ready', enabled: true });
  assert.equal(nodes.chatCode.textContent, '');
  assert.equal(nodes.chatBinding.hidden, true);
  nodes.chatQuery.onclick();
  const oldId = sent.at(-1).id;
  nodes.chatText.value = '旧设备的草稿';
  app.sync(true, 2, true);
  assert.equal(nodes.chatText.value, '');
  assert.deepEqual(sent.at(-1).params, { op: 'status' });
  await reply({ state: 'needs_binding', enabled: true, activation_code: '001234' }, oldId);
  assert.equal(nodes.chatCode.textContent, '');
  assert.equal(sent.length, 5);
  await reply({ state: 'disabled', enabled: false });
  assert.equal(nodes.chatToggle.disabled, false);
  assert.equal(nodes.chatToggle.checked, false);
});

test('manual text stays chat-only even for exact command words. No submit replay on resume', async t => {
  const { nodes, sent, app, reply } = setup(t);
  await reply({ state: 'ready', enabled: true });
  nodes.chatText.value = '坐下';
  assert.equal(sent.length, 1);
  nodes.chatForm.onsubmit({ preventDefault() {} });
  const submit = sent[1];
  assert.equal(submit.method, 'voice.chat');
  assert.equal(submit.params.text, '坐下');
  assert.equal(submit.params.op, 'submit');
  const turn = { state: 'thinking', turn_id: submit.params.turn_id };
  await reply(turn);
  assert.equal(nodes.chatCancel.hidden, false);
  nodes.chatCancel.onclick();
  assert.equal(sent[2].params.turn_id, turn.turn_id);
  assert.equal(sent[2].params.op, 'cancel');
  app.suspend();
  app.sync(true, 1, true);
  assert.deepEqual(sent.map(r => r.params.op), ['status', 'submit', 'cancel', 'status']);
  await reply({ enabled: true, state: 'error', error: 'TEXT_UNSUPPORTED' });
  assert.match(nodes.chatStatus.textContent, /拒绝/);
  nodes.chatToggle.checked = false;
  nodes.chatToggle.onchange();
  assert.equal(sent.at(-1).params.op, 'disable');
  await reply({ enabled: false, state: 'disabled' });
  assert.equal(nodes.chatToggle.checked, false);
});

test('spoken chat does not overwrite a draft, replay a poll, or replace a busy turn', async t => {
  const { nodes, sent, app, reply } = setup(t);
  await reply({ state: 'standby', enabled: true });
  nodes.chatText.value = '我还没写完';
  nodes.chatQuery.onclick();
  const oldPoll = sent.at(-1);
  assert.equal(app.submitSpeech('  讲个笑话  '), '');
  const { params, id } = sent.at(-1);
  assert.deepEqual(params, { op:'submit', text:'讲个笑话', turn_id:params.turn_id });
  assert.match(params.turn_id, /^[0-9a-f]{32}$/);
  assert.match(app.submitSpeech('重复'), /未发送/);
  assert.equal(sent.length, 3);
  await reply({state:'thinking', turn_id:params.turn_id},id);
  await reply({state:'ready', enabled:true}, oldPoll.id);
  assert.match(nodes.phoneChatStatus.textContent, /小鸭正在想/);
  assert.equal(nodes.chatText.value, '我还没写完');
  assert.match(app.submitSpeech('另一个问题'), /未发送/);
  nodes.chatQuery.onclick();
  await reply({state:'speaking',enabled:true,turn:{turn_id:params.turn_id, reply_text:'坐下'}});
  assert.equal(nodes.phoneChatReply.textContent, '坐下');
  nodes.phoneChatCancel.onclick();
  assert.deepEqual(sent.at(-1).params,{op:'cancel',turn_id:params.turn_id});
  assert.deepEqual(sent.map(r=>r.params.op), ['status','status','submit','status','cancel']);
  nodes.phoneTranscript.textContent = '旧的对话';
  app.sync(true,2,true);
  assert.equal(nodes.phoneTranscript.textContent,'');
  assert.equal(nodes.phoneChatReply.textContent,'');
});

test('no auto-enable, queue, or replay when chat is unavailable', async t => {
  const {nodes,sent,app,reply} = setup(t);
  assert.match(app.submitSpeech('测试'), /未发送/);
  for (const state of ['disabled','needs_binding','checking','connecting','thinking','speaking','error','unknown']) {
    await reply({enabled:state!=='disabled',state});
    assert.match(app.submitSpeech('测试'), /未发送/);
    nodes.chatQuery.onclick();
  }
  await reply({enabled:true,state:'ready'});
  assert.match(app.submitSpeech('鸭'.repeat(342)), /未发送/);
  nodes.chatToggle.checked = false;
  nodes.chatToggle.onchange();
  assert.match(app.submitSpeech('关开关时'), /未发送/);
  app.suspend();
  assert.match(app.submitSpeech('退后台'), /未发送/);
  app.sync(true,1,true);
  await reply({enabled:true,state:'ready'});
  assert.ok(sent.every(r=>['status','disable'].includes(r.params.op)));
});

test('old gateway or unavailable service never triggers a second transport', async t => {
  const { nodes, sent, app, rtc, reply } = setup(t);
  await reply(undefined, sent[0].id, { code: -32601, message: 'unknown' });
  assert.match(nodes.chatStatus.textContent, /mediad/);
  nodes.chatQuery.onclick();
  await reply(undefined, sent[1].id, { code: -32602, message: 'invalid params' });
  assert.match(nodes.chatStatus.textContent, /mediad 和 voiced/);
  nodes.chatQuery.onclick();
  await reply(undefined, sent[2].id, { code: -32603, message: 'unavailable' });
  assert.match(nodes.chatStatus.textContent, /voiced/);
  assert.equal(rtc.isOpen(), true);
  rtc.close();
  app.sync(rtc.isOpen(), 1, true);
  nodes.chatQuery.onclick();
  assert.equal(sent.length, 3);
  assert.equal(nodes.chatQuery.disabled, true);
});

test('already bound and enabled: connect, send and reconnect without a manual query or reactivation', async t => {
  const { nodes, sent, app, reply } = setup(t);
  await reply({ state: 'ready', enabled: true });
  assert.equal(nodes.chatBinding.hidden, true);
  assert.equal(nodes.chatSend.disabled, false);
  nodes.chatText.value = '你好';
  nodes.chatForm.onsubmit({ preventDefault() {} });
  assert.deepEqual(sent[1].params, { op: 'submit', turn_id: sent[1].params.turn_id, text: '你好' });
  app.sync(false, 1, true);
  assert.equal(nodes.chatSend.disabled, true);
  app.sync(true, 1, true);
  await reply({ enabled: true, state: 'ready' });
  assert.deepEqual(sent.map(r => r.params.op), ['status', 'submit', 'status']);
  assert.equal(nodes.chatSend.disabled, false);
});
