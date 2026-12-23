'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const vm = require('node:vm');
const V = require('../phone-voice.js');
const plan = (text, current = { standing: true }, options = {}) => V.planMovement(V.parse(text, options), current, options);

test('all 30 bilingual command rows match exactly and definitions remain immutable', () => {
  const ids = new Set();
  for (const command of V.commands) {
    assert.equal(ids.has(command.id), false, command.id); ids.add(command.id);
    assert.ok(command.label && command.phrases.length);
    assert.ok(Object.isFrozen(command)); assert.ok(Object.isFrozen(command.phrases));
    for (const phrase of command.phrases) assert.equal(V.parse(phrase), command, phrase);
  }
  assert.equal(ids.size, 30); assert.ok(Object.isFrozen(V.commands));
  assert.equal(V.templates.length, 10); assert.ok(Object.isFrozen(V.DEFAULT_LIMITS));
});

test('prefixes, Chinese recognition spacing, English case and documented joined forms normalize', () => {
  for (const text of ['小鸭，请起身！', '鸭子起身。', '请，小鸭，起身', '请鸭子起身', '请 起 身', '“起身”',
    'Duck, please STAND UP!', 'Please duck, standup.', ' Please, get up ', 'ＳＴＡＮＤ']) assert.equal(V.parse(text)?.id, 'stand', text);
  assert.equal(V.parse('sitdown').id, 'sit'); assert.equal(V.parse('poweroff').id, 'power_shutdown');
  for (const text of ['鸭子鸭子起身', '请请起身', '鸭子小鸭起身', '亲爱的鸭子起身', 'duck duck stand', 'please please stand']) assert.equal(V.parse(text), null, text);
});

test('negated, questioned, composite and mentioned commands never trigger contained words', () => {
  for (const text of ['不要起身', '别关机', '请不要关机', '先不要前进', '不许翻滚', '取消关机', '取消起身',
    '不是左转', '禁止张嘴', '关闭嘴巴不要动', '你能起身吗', '我说起身', '说一下起身', '如果关机',
    '前进然后停止', '前进，停止', '关机或者重启', '停止播放并张嘴', '鸭子，请别重启', '不要，关机', '起身？', '前进?',
    "Don't move forward", 'Do not stand up', "Duck, please don't move forward", 'Never start',
    'Forward then sit down', 'Forward and stop', 'stop sound and open mouth', 'say stop', 'Stand?', 'Restart and start',
    '前进两秒再坐下', 'Move forward two seconds and one step', 'Move forward for two seconds please']) assert.equal(V.parse(text), null, text);
});

test('all fixed commands, configured movement and power route exclusively to the existing handler', () => {
  for (const command of V.commands) for (const phrase of command.phrases)
    assert.deepEqual(V.routeSpeech(phrase), {kind:'command', command});
  for (const text of ['小鸭，请坐下！','前进两步','Forward for .5 seconds','Stop','关机'])
    assert.deepEqual(V.routeSpeech(text), {kind:'command', command:V.parse(text)});
});

test('noncommands preserve the original sentence. Invalid parameters and empty speech are rejected', () => {
  for (const text of ['你会坐下吗？','不要坐下','先前进再坐下','  讲 个 故 事！  ','How do I sit down?','What is Hello?'])
    assert.deepEqual(V.routeSpeech(text), {kind:'chat', text:text.trim()});
  for (const value of [null, ' ', '坐\u0000下']) assert.equal(V.routeSpeech(value).kind,'reject');
  for (const text of ['前进0秒','后退101步','左移两步','前进两秒','Forward for 3 seconds'])
    assert.deepEqual(V.routeSpeech(text, {maxDurationSeconds:1}), {kind:'reject',reason:'invalid_parameter'});
});

test('unknown input and removed voice entry points never match an action', () => {
  for (const text of [null, undefined, 1, true, {}, ['关机'], '', ' ', '请', '小鸭', 'constructor', '__proto__', 'toString',
    '关机<script>', '关机' + ' '.repeat(256), '把舵机转到一百度', '删除模型', '安装更新', '确认关机', 'Confirm',
    '开启相机', '关闭相机', '相机预览', '开启板载语音', '关闭鸭子语音', '开启视觉检测', '关闭视觉检测',
    '开启嘴巴联动', '关闭声音联动', '打开控制页', '功能页面', '系统信息', '设置页面', '归零运动', '坐站切换', '低头啄食']) assert.equal(V.parse(text), null, String(text));
});

test('action targets, initialization, sounds and power retain distinct meanings', () => {
  assert.equal(V.parse('Stand').control, 'stand'); assert.equal(V.parse('Start').control, 'init');
  assert.equal(V.parse('Restart').action, 'reboot'); assert.equal(V.parse('Sit down').control, 'sit');
  assert.equal(V.parse('捡东西').action, 'ground_pick'); assert.equal(V.parse('Pick').action, 'ground_pick');
  assert.equal(V.parse('啄啄').kind, 'sound'); assert.equal(V.parse('Peck sound').tag, 'peck');
  assert.equal(V.parse('停止').kind, 'control'); assert.equal(V.parse('Stop sound').kind, 'audioStop');
  assert.equal(V.parse('Close mouth').control, 'mouth_close'); assert.equal(V.parse('Relax').control, 'relax');
  assert.equal(V.parse('关机').kind, 'power'); assert.equal(V.parse('关机').action, 'shutdown');
  assert.deepEqual(V.commands.filter(c => c.kind === 'sound').map(c => c.tag).sort(), ['alarm', 'greet', 'inquire', 'peck', 'chirp', 'coo', 'laugh', 'wheee'].sort());
});

test('whole parameter templates normalize Chinese, Arabic and English numbers and units', () => {
  const cases = [
    ['前进1秒', 'move_forward', 'seconds', 1, 1000], ['后退两秒', 'move_back', 'seconds', 2, 2000],
    ['前进零点五秒', 'move_forward', 'seconds', .5, 500], ['后退0.25秒', 'move_back', 'seconds', .25, 250],
    ['前进 两 步', 'move_forward', 'steps', 2, 600], ['后退五步', 'move_back', 'steps', 5, 1500],
    ['前进半米', 'move_forward', 'meters', .5, 3000], ['后退零点五米', 'move_back', 'meters', .5, 3000],
    ['前进50厘米', 'move_forward', 'meters', .5, 3000], ['后退五十厘米', 'move_back', 'meters', .5, 3000],
    ['Forward for two seconds', 'move_forward', 'seconds', 2, 2000], ['Move backward for one second', 'move_back', 'seconds', 1, 1000],
    ['Forward one step', 'move_forward', 'steps', 1, 300], ['Move backward 2 steps', 'move_back', 'steps', 2, 600],
    ['Move forward half a meter', 'move_forward', 'meters', .5, 3000], ['Go back 0.5 metres', 'move_back', 'meters', .5, 3000],
    ['Duck, please move forward fifty centimeters.', 'move_forward', 'meters', .5, 3000],
    ['Move backward fifty centimetres', 'move_back', 'meters', .5, 3000],
    ['Forward for one point five seconds', 'move_forward', 'seconds', 1.5, 1500],
    ['Backward for one and a half seconds', 'move_back', 'seconds', 1.5, 1500],
    ['Forward twenty-one steps', 'move_forward', 'steps', 21, 6300],
    ['前进一百步', 'move_forward', 'steps', 100, 30000], ['Forward one hundred steps', 'move_forward', 'steps', 100, 30000],
    ['右移2秒', 'move_right', 'seconds', 2, 2000], ['Move left for two seconds', 'move_left', 'seconds', 2, 2000],
    ['左转半秒', 'turn_left', 'seconds', .5, 500], ['Turn right for 1.5 seconds', 'turn_right', 'seconds', 1.5, 1500]
  ];
  for (const [text, id, unit, value, durationMs] of cases) {
    const parsed = V.parse(text);
    assert.ok(parsed, text); assert.equal(parsed.id, id, text); assert.deepEqual(parsed.parameter, { unit, value }, text);
    assert.equal(parsed.durationMs, durationMs, text); assert.ok(Object.isFrozen(parsed));
  }
});

test('invalid, negative, mixed and out-of-range parameters do not degrade to continuous movement', () => {
  for (const text of ['前进秒', '前进0秒', '前进负一秒', '前进-1秒', '前进+1秒', '前进1.2.3秒', '前进一两秒', '前进零十秒',
    '前进一百一步', '前进零点点五米', '前进半步', '后退1.5步', '前进31秒', '前进101步', '前进5.01米', '前进501厘米',
    '前进两秒两步', '前进1分钟', '前进1秒前进', '左移两步', '左转半米', 'Forward seconds', 'Forward zero seconds',
    'Forward minus one second', 'Forward -1 seconds', 'Forward one point twenty seconds', 'Forward two half seconds',
    'Forward for 1 second 2 steps', 'Forward for one two seconds', 'Backward for 0.5 steps', 'Move right two steps',
    'Forward 1e1 seconds', 'Forward Infinity meters', 'Forward NaN steps', 'Forward for .00000001 seconds']) assert.equal(V.parse(text), null, text);
});

test('configured duration, step and distance ceilings apply in parser and again in movement planner', () => {
  const options = { maxDurationSeconds: 120, maxSteps: 400, maxDistanceMeters: 20 };
  assert.equal(V.parse('前进四百步', options).durationMs, 120000);
  assert.equal(V.parse('Forward four hundred steps', options).durationMs, 120000);
  assert.equal(V.parse('前进二十米', options).durationMs, 120000);
  assert.equal(V.parse('Forward 21 meters', options), null);
  assert.equal(V.parse('前进5米', { maxDurationSeconds: 20 }), null, 'Derived time also obeys ceiling');
  assert.equal(V.parse('前进2秒', { maxDurationSeconds: NaN }), null);
  assert.throws(() => V.planMovement(V.parse('前进5秒'), {}, { maxDurationSeconds: 4 }), /范围/);
});

test('ordinary forward/back and lateral commands persist; turns use configured speed for one second', () => {
  assert.deepEqual(plan('前进').velocity, { vx: .1, vy: 0, vyaw: 0 });
  assert.equal(plan('Forward').mode, 'continuous'); assert.equal(plan('Forward').durationMs, null);
  assert.deepEqual(plan('右移').velocity, { vx: 0, vy: .1, vyaw: 0 });
  assert.deepEqual(plan('左移').velocity, { vx: 0, vy: -.1, vyaw: 0 });
  assert.equal(plan('Move right').durationMs, null);
  assert.deepEqual(plan('Turn left', {}, { turnSpeed: .2 }).velocity, { vx: 0, vy: 0, vyaw: .2 });
  assert.deepEqual(plan('Turn right').velocity, { vx: 0, vy: 0, vyaw: -.1 });
  assert.equal(plan('左转').durationMs, 1000); assert.equal(plan('右转').mode, 'timed');
});

test('repeated backward and faster/slower obey direction, cap and zero without floating drift', () => {
  let current = { standing: true };
  const forward = [];
  for (const phrase of ['前进', '加速', '加速', '加速', '加速']) { current = { ...plan(phrase, current), standing: true }; forward.push(current.velocity.vx); }
  assert.deepEqual(forward, [.1, .2, .3, .4, .4]);
  assert.equal(plan('前进', current).velocity.vx, .1, 'Forward resets to +0.1');
  const backward = [];
  for (const phrase of ['后退', '后退', '后退', '后退', '后退']) { current = { ...plan(phrase, current), standing: true }; backward.push(current.velocity.vx); }
  assert.deepEqual(backward, [-.1, -.2, -.3, -.4, -.4]);
  current = { ...plan('后退', { standing: true }), standing: true };
  const values = [current.velocity.vx];
  for (const phrase of ['加速', '减速', '减速', '减速']) { current = { ...plan(phrase, current), standing: true }; values.push(current.velocity.vx); }
  assert.deepEqual(values, [-.1, -.2, -.1, 0, 0]);
  assert.equal(plan('加速', current).velocity.vx, .1); assert.equal(plan('减速').velocity.vx, 0);
});

test('acceleration rejects timed, lateral, turning, manual or unconfirmed rest states', () => {
  for (const state of [plan('前进2秒'), plan('左移'), plan('右转'), { velocity: { vx: .1 }, mode: 'idle' }, { standing: false }])
    for (const phrase of ['加速', '减速']) assert.throws(() => plan(phrase, state), /先|范围/);
  assert.throws(() => plan('加速', { velocity: { vx: NaN }, mode: 'continuous' }), /未知/);
});

test('every new move zeros other axes and parameter tasks never inherit backward acceleration', () => {
  const previous = { velocity: { vx: -.4, vy: .1, vyaw: .2 }, mode: 'continuous' };
  assert.deepEqual(plan('前进', previous).velocity, { vx: .1, vy: 0, vyaw: 0 });
  assert.deepEqual(plan('后退两秒', previous).velocity, { vx: -.1, vy: 0, vyaw: 0 });
  assert.deepEqual(plan('左移', previous).velocity, { vx: 0, vy: -.1, vyaw: 0 });
  assert.deepEqual(plan('右转', previous).velocity, { vx: 0, vy: 0, vyaw: -.1 });
  assert.equal(plan('后退两步', previous).durationMs, 600);
  assert.equal(plan('后退半米', previous).durationMs, 3000);
  assert.equal(plan('后退半米', previous).velocity.vx, -1 / 6);
});

test('service cap saturates instead of bypassing limits; distance calibration is independent', () => {
  const current = { velocity: { vx: .3 }, mode: 'continuous' };
  assert.equal(plan('加速', current, { maxLinearSpeed: .3 }).velocity.vx, .3);
  assert.equal(plan('加速', current, { maxLinearSpeed: .3 }).limited, true);
  assert.equal(plan('后退', { velocity: { vx: -.3 } }, { maxLinearSpeed: .3 }).velocity.vx, -.3);
  assert.equal(plan('加速', { velocity: { vx: .4 }, mode: 'continuous' }, { maxLinearSpeed: 5 }).velocity.vx, .4);
  const distance = plan('Forward half a meter', {}, { distanceForwardSpeed: .2, distanceSecondsPerMeter: 8 });
  assert.equal(distance.velocity.vx, .2); assert.equal(distance.durationMs, 4000);
  assert.equal(plan('Backward half a meter', {}, { distanceBackSpeed: .15 }).velocity.vx, -.15);
  const limited = plan('Forward half a meter', {}, { maxLinearSpeed: .1 });
  assert.equal(limited.velocity.vx, .1); assert.equal(limited.limited, true);
});

test('browser export works without Node or native bridge', () => {
  const context = vm.createContext({});
  vm.runInContext(fs.readFileSync(require.resolve('../phone-voice.js'), 'utf8'), context);
  assert.equal(context.DuckPhoneVoice.parse('小鸭，请张嘴').control, 'mouth_open');
  assert.equal(context.DuckPhoneVoice.parse('Please move backward two steps').durationMs, 600);
  assert.equal(context.DuckPhoneVoice.commands.length, V.commands.length);
});
