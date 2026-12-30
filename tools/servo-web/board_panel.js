(() => {
  const el = id => document.getElementById(id);
  const buttons = [...document.querySelectorAll('[data-board-action]')];
  const cells = Array.from({length:64}, (_, i) => {
    const cell = document.createElement('span');
    cell.textContent = '—'; cell.title = `分区 ${i}`;
    el('tofGrid').appendChild(cell); return cell;
  });
  const names = {live:'实时', starting:'初始化', stale:'数据停滞', error:'失败', ok:'完成', busy:'进行中', idle:'未测试'};
  let enabled = false, busy = false, sending = false;
  let nameBusy = false, storedName = null;
  const nameInput = el('bluetoothName');
  function setNameButtons() {
    const unavailable = !enabled || nameBusy;
    el('bluetoothRead').disabled = unavailable;
    nameInput.disabled = unavailable || storedName === null;
    el('bluetoothSave').disabled = nameInput.disabled || nameInput.value.trim() === storedName;
  }
  async function updateName(save) {
    if (!enabled || nameBusy || (save && el('bluetoothSave').disabled)) return;
    const result = el('bluetoothResult');
    const options = {cache:'no-store', signal:AbortSignal.timeout(8000)};
    nameBusy = true;
    setNameButtons();
    result.textContent = save ? '正在保存…' : '正在读取…';
    try {
      if (save) {
        const name = nameInput.value.trim();
        if (!name || [...name].length > 24) throw new Error('请输入 1–24 个字符');
        options.method = 'POST';
        options.headers = {'Content-Type':'application/json'};
        options.body = JSON.stringify({name});
      }
      const response = await fetch('/api/board/bluetooth-name', options);
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      if (typeof data.name !== 'string' || !data.name.trim()) throw new Error('未返回蓝牙名称');
      storedName = nameInput.value = data.name;
      result.style.color = 'var(--acc)';
      result.textContent = save ? `已保存「${storedName}」，请稍等几秒后用手机重新扫描。` : `当前名称 · ${storedName}`;
    } catch (error) {
      result.style.color = 'var(--bad)';
      result.textContent = (save ? '保存失败：' : '读取失败：') + error.message;
    } finally { nameBusy = false; setNameButtons(); }
  }
  nameInput.addEventListener('input', setNameButtons);
  el('bluetoothRead').addEventListener('click', () => updateName(false));
  el('bluetoothSave').addEventListener('click', () => updateName(true));
  let calibrationLoaded = false, calibrationSupported = false, calibrationLive = false, accelerationLive = false;
  let calibrationBusy = null;
  let chipCalibration = null, chipSaved = false;
  const calibrationButton = el('imuRecordOffset');
  const chipStart = el('imuStartAcceleration');
  const chipCapture = el('imuCaptureAcceleration');
  const chipSave = el('imuSaveAcceleration');
  const faces = ['X+', 'X-', 'Y+', 'Y-', 'Z+', 'Z-'];
  const calibrationMessages = {
    tilt: ['正在检查连续的新鲜、静止 IMU 数据，请保持站稳。', '偏移已保存，下次启动机器人控制时自动生效。', '记录偏移失败'],
    'acceleration-start': ['正在开启 BNO085 动态校准…', '校准已开始，摆稳第一面后点击「采集这一面」。', '开启芯片校准失败'],
    'acceleration-face': ['正在采集，请保持这一面静止约 2 秒。', '这一面已采集，请换一面后继续。', '采集失败'],
    'acceleration-save': ['请保持机身静止约 5 秒，等待芯片确认保存。', '已保存到 BNO085，断电上电后可复测。', '保存到芯片失败'],
  };
  const angle = value => (value * 180 / Math.PI).toFixed(2);
  const freshAge = age => Number.isFinite(age) && age >= 0 && age <= 100;
  function tiltText(tilt) {
    if (!Number.isFinite(tilt?.pitch_rad) || !Number.isFinite(tilt?.roll_rad)) return null;
    return `俯仰 ${angle(tilt.pitch_rad)}° · 横滚 ${angle(tilt.roll_rad)}°`;
  }
  function updateCalibrationLive(bno) {
    calibrationLive = bno?.status === 'live' && freshAge(bno.age_ms);
    accelerationLive = calibrationLive && freshAge(bno.accel_age_ms) && freshAge(bno.gyro_age_ms);
    const gyro = el('bnoGyroAccuracy');
    const level = calibrationLive && freshAge(bno.gyro_age_ms) ? bno.gyro_accuracy : null;
    const known = Number.isInteger(level) && level >= 0 && level <= 3;
    gyro.hidden = !enabled;
    gyro.textContent = known ? `陀螺仪精度 ${level}/3 · ${['不可靠', '低', '中', '高'][level]}` : '陀螺仪精度 —';
    gyro.style.color = level === 0 ? 'var(--bad)' : known && level >= 2 ? 'var(--acc)' : 'var(--warn)';
    const tilt = calibrationLive ? tiltText(bno.tilt) : null;
    el('imuLiveTilt').textContent = '实时机身姿态 · ' + (tilt ?? '俯仰 —° · 横滚 —°');
    setCalibrationButtons();
  }
  function setCalibrationButtons() {
    const available = enabled && calibrationSupported && calibrationBusy === null;
    calibrationButton.disabled = !available || !calibrationLive;
    const chipAvailable = available && accelerationLive && chipCalibration !== null;
    chipStart.disabled = !chipAvailable;
    chipCapture.disabled = !chipAvailable || !chipCalibration.active || chipCalibration.faces.length >= faces.length;
    chipSave.disabled = !chipAvailable || !chipCalibration.active || !chipCalibration.canSave;
    calibrationButton.textContent = calibrationBusy === 'tilt' ? '正在记录，请保持站稳…' : '记录偏移';
    chipStart.textContent = chipCalibration?.active ? '重新开始芯片校准' : '开始芯片校准';
  }
  function showCalibration(data) {
    calibrationSupported = data.supported === true;
    el('imuCalibration').hidden = false;
    const saved = data.calibration;
    const tilt = saved?.tilt_recorded === false ? null : tiltText(saved);
    el('imuCalibrationSaved').textContent = tilt ? `已记录安装偏移 · ${tilt}` : '尚未记录安装偏移';
    chipCalibration = typeof data.acceleration_active === 'boolean' && Array.isArray(data.acceleration_faces) ? {
      active:data.acceleration_active,
      faces:faces.filter(face => data.acceleration_faces.includes(face)),
      canSave:data.acceleration_can_save === true,
    } : null;
    const progress = el('imuAccelerationProgress');
    if (chipCalibration?.active) {
      chipSaved = false;
      const signedFaces = chipCalibration.faces.join('、').replaceAll('-', '−');
      progress.textContent = signedFaces ? `已采集 ${chipCalibration.faces.length} 面 · ${signedFaces}` : '已采集 0 面';
    } else if (chipCalibration) {
      chipSaved ||= data.acceleration_saved === true;
      progress.textContent = chipSaved ? '芯片已确认保存' : '等待开始芯片校准';
    } else {
      progress.textContent = calibrationSupported ? '请更新板端调试台以使用芯片校准' : '芯片校准不可用';
    }
    if (data.error) el('imuCalibrationResult').textContent = data.error;
    setCalibrationButtons();
  }
  async function loadCalibration() {
    calibrationLoaded = true;
    try {
      const response = await fetch('/api/imu/calibration', {cache:'no-store', signal:AbortSignal.timeout(4000)});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      showCalibration(data);
    } catch (error) {
      el('imuCalibration').hidden = false;
      el('imuCalibrationSaved').textContent = '安装校准读取失败';
      el('imuAccelerationProgress').textContent = '芯片校准进度读取失败';
      el('imuCalibrationResult').textContent = error.message;
    }
  }
  function badge(id, state) {
    el(id).textContent = names[state] || state || '等待';
    el(id).style.color = state === 'error' ? 'var(--bad)' : ['live','ok'].includes(state) ? 'var(--acc)' : 'var(--warn)';
  }
  function setButtons() { buttons.forEach(button => { button.disabled = !enabled || busy || sending; }); }
  function source(id, url) {
    if (url && el(id).getAttribute('src') !== url) el(id).setAttribute('src', url);
  }
  function render(data) {
    const connected = !enabled && data.enabled === true;
    enabled = data.enabled === true;
    if (connected && storedName === null) updateName(false);
    setNameButtons();
    el('boardPanel').hidden = !enabled;
    if (!enabled) { updateCalibrationLive(null); return; }
    el('boardConnection').textContent = '已连接';
    el('boardConnection').style.color = 'var(--acc)';
    const {bno085:bno, lsm6dsv16x:lsm, vl53l5cx:tof} = data.sensors;
    updateCalibrationLive(bno);
    if (!calibrationLoaded) loadCalibration();
    badge('bnoStatus', bno.status);
    el('bnoMessage').textContent = bno.message + ' · ' + el('bnoGyroAccuracy').textContent;
    if (calibrationLive && freshAge(bno.gyro_age_ms) && bno.gyro_accuracy === 0) {
      el('bnoStatus').textContent = '姿态实时 · 陀螺仪不可靠';
      el('bnoStatus').style.color = 'var(--bad)';
      el('bnoMessage').textContent += '。调试台独立初始化传感器，robotd 启动时会重新开启陀螺仪动态校准。';
    }
    badge('lsmStatus', lsm.status); el('lsmMessage').textContent = lsm.message;
    el('lsmGyro').textContent = '角速度 XYZ：' + (lsm.status === 'live' && lsm.gyro_dps ?
      lsm.gyro_dps.map(v => v.toFixed(3)).join(' / ') + ' °/s · WHO_AM_I 0x' + lsm.who_am_i.toString(16).toUpperCase() : '—');
    badge('tofStatus', tof.status); el('tofMessage').textContent = tof.message;
    const distances = tof.status === 'live' ? tof.distances_mm || [] : [];
    const valid = distances.filter(Number.isFinite);
    el('tofRange').textContent = valid.length ? `有效 ${valid.length}/64 · 最近 ${Math.min(...valid)} mm · 最远 ${Math.max(...valid)} mm` : '暂无有效距离';
    cells.forEach((cell, i) => {
      const mm = distances[i], ok = Number.isFinite(mm);
      cell.textContent = ok ? mm : '—';
      cell.style.background = ok ? `hsl(${Math.min(220, Math.max(0, mm) / 4000 * 220)},45%,23%)` : '#243029';
    });
    const media = data.media;
    busy = Boolean(media.busy); setButtons();
    for (const group of ['audio','camera']) {
      badge(group + 'Status', media[group].status);
      el(group + 'Message').textContent = media[group].message;
    }
    const files = media.files || {};
    el('recordingResult').hidden = !files['mic.wav'] && !files['mic_left_loud.wav'];
    el('recordingPlayer').hidden = !files['mic_left_loud.wav'];
    el('recordingDownload').hidden = !files['mic_left_loud.wav'];
    source('recordingPlayer', files['mic_left_loud.wav']);
    if (files['mic_left_loud.wav']) el('recordingDownload').href = files['mic_left_loud.wav'];
    el('rawRecordingDownload').hidden = !files['mic.wav'];
    if (files['mic.wav']) el('rawRecordingDownload').href = files['mic.wav'];
    el('cameraResult').hidden = !files['camera.jpg'];
    source('cameraPreview', files['camera.jpg']);
    if (files['camera.jpg']) el('cameraDownload').href = files['camera.jpg'];
  }
  async function poll() {
    try {
      const response = await fetch('/api/board', {cache:'no-store', signal:AbortSignal.timeout(4000)});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      render(await response.json());
    } catch (error) {
      enabled = false; setButtons(); setNameButtons();
      updateCalibrationLive(null);
      el('boardConnection').textContent = '连接中断：' + error.message;
      el('boardConnection').style.color = 'var(--bad)';
      ['bnoStatus','lsmStatus','tofStatus'].forEach(id => badge(id, 'stale'));
      el('bnoMessage').textContent = '连接中断，暂无有效陀螺仪精度';
      el('lsmGyro').textContent = '角速度 XYZ：—';
      cells.forEach(cell => { cell.textContent = '—'; cell.style.background = '#243029'; });
      el('tofRange').textContent = '连接中断，暂无有效距离';
    } finally {
      setTimeout(poll, enabled ? 250 : 2000);
    }
  }
  buttons.forEach(button => button.addEventListener('click', async () => {
    if (!enabled || busy || sending) return;
    const action = button.dataset.boardAction;
    const group = action.startsWith('camera_') ? 'camera' : 'audio';
    sending = true; setButtons();
    el(group + 'Message').textContent = '正在提交…';
    try {
      const response = await fetch('/api/board/action', {method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({action}), signal:AbortSignal.timeout(5000)});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || `HTTP ${response.status}`);
      busy = true;
    } catch (error) {
      badge(group + 'Status', 'error');
      el(group + 'Message').textContent = error.message;
    } finally { sending = false; setButtons(); }
  }));
  async function recordCalibration(kind, button) {
    if (button.disabled) return;
    const [pending, success, failure] = calibrationMessages[kind];
    const result = el('imuCalibrationResult');
    calibrationBusy = kind; setCalibrationButtons();
    result.textContent = pending;
    try {
      const response = await fetch('/api/imu/calibration', {method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify(kind === 'tilt' ? {} : {kind}), signal:AbortSignal.timeout(12000)});
      const data = await response.json();
      if (response.ok || typeof data.acceleration_active === 'boolean') showCalibration(data);
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      if (kind === 'acceleration-save' && data.acceleration_saved !== true) throw new Error('芯片未确认保存');
      result.textContent = kind === 'acceleration-face' && chipCalibration?.canSave ?
        '已采集足够的面，可以保存到芯片。' : success;
    } catch (error) {
      result.textContent = `${failure}：${error.message}`;
    } finally { calibrationBusy = null; setCalibrationButtons(); }
  }
  calibrationButton.addEventListener('click', () => recordCalibration('tilt', calibrationButton));
  chipStart.addEventListener('click', () => recordCalibration('acceleration-start', chipStart));
  chipCapture.addEventListener('click', () => recordCalibration('acceleration-face', chipCapture));
  chipSave.addEventListener('click', () => recordCalibration('acceleration-save', chipSave));
  setButtons(); poll();
})();
