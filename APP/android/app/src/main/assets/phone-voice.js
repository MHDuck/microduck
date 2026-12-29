(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.DuckPhoneVoice = api;
})(typeof globalThis === 'object' ? globalThis : this, function () {
  'use strict';

  const commands = [
    { id: 'stand', label: '起来', phrases: ['起来', '起身', '站起来', '起立', 'Stand up', 'Stand', 'Get up', 'standup'], kind: 'control', control: 'stand' },
    { id: 'init', label: '初始化', phrases: ['初始化', 'Init', 'Initialize', 'Start'], kind: 'control', control: 'init' },
    { id: 'relax', label: '放松', phrases: ['放松', '卸力', '松开', 'Relax'], kind: 'control', control: 'relax' },
    { id: 'stop', label: '停止', phrases: ['停止', '停下', '停下来', 'Stop', 'Halt'], kind: 'control', control: 'stop' },
    { id: 'sit', label: '坐下', phrases: ['坐下', '坐好', 'Sit', 'Sit down', 'sitdown'], kind: 'control', control: 'sit' },
    { id: 'roulade', label: '翻滚', phrases: ['翻滚', '打个滚', 'Roll over', 'Roll'], kind: 'action', action: 'roulade' },
    { id: 'ground_pick', label: '捡东西', phrases: ['捡东西', '捡起来', '拾取', 'Pick up', 'Pick it up', 'Pick', 'Ground pick'], kind: 'action', action: 'ground_pick' },
    { id: 'kick_left', label: '左踢腿', phrases: ['左踢腿', '踢左腿', 'Kick left leg', 'Left kick'], kind: 'action', action: 'kick_left' },
    { id: 'kick_right', label: '右踢腿', phrases: ['右踢腿', '踢右腿', 'Kick right leg', 'Right kick'], kind: 'action', action: 'kick_right' },
    { id: 'mouth_open', label: '张嘴', phrases: ['张嘴', '张开嘴', 'Open mouth', 'Open your mouth'], kind: 'control', control: 'mouth_open' },
    { id: 'mouth_close', label: '闭嘴', phrases: ['闭嘴', '闭上嘴', 'Close mouth', 'Close your mouth'], kind: 'control', control: 'mouth_close' },
    { id: 'move_forward', label: '前进', phrases: ['前进', '向前', '往前走', 'Forward', 'Go forward', 'Move forward'], kind: 'move', axis: 'vx', direction: 1 },
    { id: 'move_back', label: '后退', phrases: ['后退', '向后', '往后走', 'Backward', 'Go back', 'Move backward'], kind: 'move', axis: 'vx', direction: -1 },
    { id: 'faster', label: '加速', phrases: ['加速', '快一点', 'Faster', 'Speed up'], kind: 'speed', direction: 1 },
    { id: 'slower', label: '减速', phrases: ['减速', '慢一点', 'Slower', 'Slow down'], kind: 'speed', direction: -1 },
    // Document/user coordinates: the transport converts lateral signs for the board.
    { id: 'move_right', label: '右移', phrases: ['右移', '向右移', '往右移', 'Move right'], kind: 'move', axis: 'vy', direction: 1 },
    { id: 'move_left', label: '左移', phrases: ['左移', '向左移', '往左移', 'Move left'], kind: 'move', axis: 'vy', direction: -1 },
    { id: 'turn_right', label: '右转', phrases: ['右转', '向右转', 'Turn right'], kind: 'move', axis: 'vyaw', direction: -1 },
    { id: 'turn_left', label: '左转', phrases: ['左转', '向左转', 'Turn left'], kind: 'move', axis: 'vyaw', direction: 1 },
    { id: 'sound_greet', label: '打招呼', phrases: ['打招呼', '问个好', 'Say hello', 'Hello'], kind: 'sound', tag: 'greet' },
    { id: 'sound_inquire', label: '好奇', phrases: ['好奇', 'Curious'], kind: 'sound', tag: 'inquire' },
    { id: 'sound_peck', label: '啄啄', phrases: ['啄啄', 'Peck sound'], kind: 'sound', tag: 'peck' },
    { id: 'sound_chirp', label: '啾啾', phrases: ['啾啾', 'Chirp'], kind: 'sound', tag: 'chirp' },
    { id: 'sound_coo', label: '咕咕', phrases: ['咕咕', 'Coo'], kind: 'sound', tag: 'coo' },
    { id: 'sound_laugh', label: '笑一笑', phrases: ['笑一笑', '笑一个', '笑声', 'Laugh'], kind: 'sound', tag: 'laugh' },
    { id: 'sound_wheee', label: '欢呼', phrases: ['欢呼', 'Cheer'], kind: 'sound', tag: 'wheee' },
    { id: 'sound_alarm', label: '警报', phrases: ['警报', 'Alarm'], kind: 'sound', tag: 'alarm' },
    { id: 'audio_stop', label: '安静', phrases: ['安静', '停止播放', '停止声音', 'Quiet', 'Stop sound', 'Stop playback'], kind: 'audioStop' },
    { id: 'power_shutdown', label: '关机（触屏确认）', phrases: ['关机', '关闭鸭子', 'Shutdown', 'Shut down', 'Power off', 'poweroff'], kind: 'power', action: 'shutdown' },
    { id: 'power_reboot', label: '重启（触屏确认）', phrases: ['重启', '重启鸭子', 'Restart', 'Reboot'], kind: 'power', action: 'reboot' }
  ];
  const DEFAULT_LIMITS = Object.freeze({ maxDurationSeconds: 30, maxSteps: 100, maxDistanceMeters: 5,
    maxLinearSpeed: .4, maxLateralSpeed: .1, turnSpeed: .1,
    distanceForwardSpeed: 1 / 6, distanceBackSpeed: 1 / 6, distanceSecondsPerMeter: 6 });
  const templates = Object.freeze([
    ['前进 T 秒 / Forward for T seconds', '以 +0.1 m/s 前进 T 秒后归零'],
    ['后退 T 秒 / Backward for T seconds', '以 -0.1 m/s 后退 T 秒后归零'],
    ['前进 N 步 / Forward N steps', '前进 0.3 × N 秒后归零（步数近似）'],
    ['后退 N 步 / Backward N steps', '后退 0.3 × N 秒后归零（步数近似）'],
    ['前进 D 米 / Forward D meters', '按距离配置前进，默认 6 × D 秒后归零（距离近似）'],
    ['后退 D 米 / Backward D meters', '按距离配置后退，默认 6 × D 秒后归零（距离近似）'],
    ['右移 T 秒 / Move right for T seconds', '右移 T 秒后归零'],
    ['左移 T 秒 / Move left for T seconds', '左移 T 秒后归零'],
    ['右转 T 秒 / Turn right for T seconds', '右转 T 秒后归零'],
    ['左转 T 秒 / Turn left for T seconds', '左转 T 秒后归零']
  ].map(([phrase, label]) => Object.freeze({ phrases: Object.freeze([phrase]), label })));

  function normalize(text) {
    if (typeof text !== 'string' || text.length > 256 || /[?？]/.test(text)) return null;
    let sentence = text.normalize('NFKC').toLowerCase().trim()
      .replace(/[，、；：,;:“”"‘’（）()]/g, ' ').replace(/[!！。]+/g, ' ')
      .replace(/\.+$/, '').replace(/\s+/g, ' ').trim();
    sentence = sentence.replace(/^(?:duck(?: please)?|please(?: duck)?) /, '');
    if (!/[a-z]/.test(sentence)) sentence = sentence.replace(/\s/g, '').replace(/^(?:(?:鸭子|小鸭)请?|请(?:鸭子|小鸭)?)/, '');
    return sentence;
  }
  const phrases = new Map();
  for (const command of commands) {
    Object.freeze(command.phrases); Object.freeze(command);
    for (const phrase of command.phrases) phrases.set(normalize(phrase), command);
  }
  Object.freeze(commands);

  const cnDigits = { 零: 0, 〇: 0, 一: 1, 二: 2, 两: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9 };
  const enOnes = 'zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split(' ');
  const enTens = { twenty: 20, thirty: 30, forty: 40, fifty: 50, sixty: 60, seventy: 70, eighty: 80, ninety: 90 };
  function cnInteger(text) {
    if (!text) return NaN;
    if (/^[零〇一二两三四五六七八九]$/.test(text)) return cnDigits[text];
    const match = /^(?:([一二两三四五六七八九])千)?(?:零)?(?:([一二两三四五六七八九])百)?(?:零)?(?:([一二两三四五六七八九]?)十)?([零〇一二两三四五六七八九])?$/.exec(text);
    if (!match || !/[十百千]/.test(text) || /零零|零$/.test(text)) return NaN;
    const value = (cnDigits[match[1]] || 0) * 1000 + (cnDigits[match[2]] || 0) * 100
      + (match[3] === undefined ? 0 : (cnDigits[match[3]] || 1) * 10) + (cnDigits[match[4]] || 0);
    const digits = '零一二三四五六七八九';
    let canonical = '', zero = false;
    for (const [place, unit] of [[1000, '千'], [100, '百'], [10, '十'], [1, '']]) {
      const digit = Math.floor(value / place) % 10;
      if (digit) { canonical += (zero ? '零' : '') + digits[digit] + unit; zero = false; }
      else if (canonical && value % place) zero = true;
    }
    canonical = canonical.replace(/^一十/, '十');
    return canonical === text.replace(/两/g, '二').replace(/〇/g, '零').replace(/^一十/, '十') ? value : NaN;
  }
  function enInteger(text) {
    const words = text.split(' ');
    if (!words.length) return NaN;
    if (words.length === 1 && enOnes.includes(words[0])) return enOnes.indexOf(words[0]);
    if (words.length <= 2 && enTens[words[0]] && (words.length === 1 || enOnes.indexOf(words[1]) > 0 && enOnes.indexOf(words[1]) < 10))
      return enTens[words[0]] + (words.length === 1 ? 0 : enOnes.indexOf(words[1]));
    const match = /^(one|two|three|four|five|six|seven|eight|nine) (hundred|thousand)(?: (?:and )?(.+))?$/.exec(text);
    if (!match) return NaN;
    const unit = match[2] === 'hundred' ? 100 : 1000;
    const rest = match[3] ? enInteger(match[3]) : 0;
    return Number.isFinite(rest) && rest >= 0 && rest < unit ? enOnes.indexOf(match[1]) * unit + rest : NaN;
  }
  function number(text) {
    if (/^(?:\d+(?:\.\d+)?|\.\d+)$/.test(text)) return Number(text);
    if (text === '半' || text === 'half' || text === 'half a' || text === 'half an') return .5;
    if (text === 'a' || text === 'an') return 1;
    if (/^[零〇一二两三四五六七八九十百千点]+$/.test(text)) {
      const parts = text.split('点');
      if (parts.length === 1) return cnInteger(text);
      if (parts.length !== 2 || !/^[零〇一二两三四五六七八九]+$/.test(parts[1])) return NaN;
      const integer = parts[0] ? cnInteger(parts[0]) : 0;
      return integer + Number('0.' + [...parts[1]].map(char => cnDigits[char]).join(''));
    }
    text = text.replace(/([a-z])-([a-z])/g, '$1 $2');
    const half = /^(.+) and a half$/.exec(text);
    if (half) return enInteger(half[1]) + .5;
    const parts = text.split(' point ');
    if (parts.length === 1) return enInteger(text);
    if (parts.length !== 2) return NaN;
    const decimals = parts[1].split(' ').map(word => enOnes.indexOf(word));
    if (decimals.some(digit => digit < 0 || digit > 9)) return NaN;
    return enInteger(parts[0]) + Number('0.' + decimals.join(''));
  }
  function limit(options, name) {
    const value = options[name] === undefined ? DEFAULT_LIMITS[name] : options[name];
    if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0) throw new Error('语音参数范围配置无效');
    return value;
  }
  function duration(parameter, options) {
    if (!parameter || !Number.isFinite(parameter.value) || parameter.value <= 0) throw new Error('语音参数必须是正数');
    let seconds;
    if (parameter.unit === 'steps') {
      if (!Number.isInteger(parameter.value) || parameter.value > limit(options, 'maxSteps')) throw new Error('步数超出语音配置范围');
      seconds = .3 * parameter.value;
    } else if (parameter.unit === 'meters') {
      if (parameter.value > limit(options, 'maxDistanceMeters')) throw new Error('距离超出语音配置范围');
      seconds = limit(options, 'distanceSecondsPerMeter') * parameter.value;
    } else if (parameter.unit === 'seconds') seconds = parameter.value;
    else throw new Error('语音参数单位无效');
    if (seconds > limit(options, 'maxDurationSeconds')) throw new Error('运行时间超出语音配置范围');
    const milliseconds = Math.round(seconds * 1000 * 1e6) / 1e6;
    if (milliseconds < 1) throw new Error('运行时间过短');
    return milliseconds;
  }

  // A recognized parameter template with a refused value is not a chat fallback.
  const invalidParameter = Symbol('invalidParameter');
  function matchCommand(text, options) {
    const sentence = normalize(text);
    if (!sentence) return null;
    if (phrases.has(sentence)) return phrases.get(sentence);
    for (const command of commands) {
      if (command.kind !== 'move') continue;
      for (const phrase of command.phrases) {
        const prefix = normalize(phrase), chinese = /[\u3400-\u9fff]/.test(prefix);
        const pattern = chinese ? '^' + prefix + '(.+?)(厘米|米|秒|步)$'
          : '^' + prefix + '(?: for)? (.+?) (seconds?|steps?|met(?:er|re)s?|centimet(?:er|re)s?)$';
        const match = new RegExp(pattern).exec(sentence);
        if (!match) continue;
        let value = number(match[1]);
        const unit = /^(秒|seconds?)$/.test(match[2]) ? 'seconds' : /^(步|steps?)$/.test(match[2]) ? 'steps' : 'meters';
        if (command.axis !== 'vx' && unit !== 'seconds') return invalidParameter;
        if (/^(厘米|centi)/.test(match[2])) value /= 100;
        const parameter = Object.freeze({ unit, value });
        try {
          const durationMs = duration(parameter, options);
          return Object.freeze({ ...command, parameter, durationMs });
        } catch { return invalidParameter; }
      }
    }
    return null;
  }

  function parse(text, options = {}) {
    const match = matchCommand(text, options);
    return match === invalidParameter ? null : match;
  }

  // Only call for a current, released recording's final text. Never reclassify
  // after executing a command, and never feed replies or typed chat into this.
  function routeSpeech(text, options = {}) {
    if (typeof text !== 'string' || !text.trim() ||
        /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\ud800-\udfff]/u.test(text))
      return { kind: 'reject', reason: 'invalid_text' };
    const command = matchCommand(text, options);
    if (command === invalidParameter) return { kind: 'reject', reason: 'invalid_parameter' };
    if (command) return { kind: 'command', command };
    return { kind: 'chat', text: text.trim() };
  }

  function planMovement(command, current = {}, options = {}) {
    if (!command || !['move', 'speed'].includes(command.kind)) throw new Error('不是移动口令');
    const previous = { vx: 0, vy: 0, vyaw: 0, ...current.velocity };
    if (Object.values(previous).some(value => typeof value !== 'number' || !Number.isFinite(value))) throw new Error('当前移动状态未知');
    const maximum = Math.min(.4, limit(options, 'maxLinearSpeed'));
    const velocity = { vx: 0, vy: 0, vyaw: 0 };
    let axis = command.axis, requested, durationMs = null;
    if (command.kind === 'speed') {
      if (current.mode === 'timed' || previous.vy !== 0 || previous.vyaw !== 0 || previous.vx !== 0 && current.mode !== 'continuous')
        throw new Error('加减速只适用于持续前后移动，请先停止或等待完成');
      if (previous.vx === 0 && current.standing !== true) throw new Error('请先确认鸭子已站稳，再调整速度');
      axis = 'vx';
      const sign = previous.vx < 0 ? -1 : 1;
      requested = sign * Math.max(0, Math.round((Math.abs(previous.vx) + command.direction * .1) * 1e9) / 1e9);
    } else {
      if (!['vx', 'vy', 'vyaw'].includes(axis) || ![1, -1].includes(command.direction)) throw new Error('移动方向无效');
      if (command.parameter) durationMs = duration(command.parameter, options);
      else if (axis === 'vyaw') durationMs = 1000;
      if (command.parameter?.unit === 'meters') requested = command.direction * limit(options, command.direction > 0 ? 'distanceForwardSpeed' : 'distanceBackSpeed');
      else if (axis === 'vyaw') requested = command.direction * limit(options, 'turnSpeed');
      else if (!command.parameter && axis === 'vx' && command.direction < 0 && previous.vx < 0)
        requested = Math.round((previous.vx - .1) * 1e9) / 1e9;
      else requested = command.direction * .1;
    }
    const cap = axis === 'vx' ? maximum : axis === 'vy' ? Math.min(.1, limit(options, 'maxLateralSpeed')) : limit(options, 'turnSpeed');
    velocity[axis] = Math.max(-cap, Math.min(cap, requested)) || 0;
    return { velocity, axis, durationMs, mode: durationMs === null ? 'continuous' : 'timed', limited: Math.abs(requested) > cap };
  }
  return { commands, templates, DEFAULT_LIMITS, parse, routeSpeech, planMovement };
});
