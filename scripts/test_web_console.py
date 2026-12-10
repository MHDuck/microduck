"""Browser regression tests with mocked RPC: no robot or network connection.

Run with Playwright installed; WEB_TEST_BROWSER can select an installed browser.
"""
import importlib.util
import os
from pathlib import Path
import unittest


@unittest.skipUnless(importlib.util.find_spec("playwright"), "Playwright is required")
class StandUpButtons(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright

        self.runtime = await async_playwright().start()
        options = {"headless": True}
        if os.environ.get("WEB_TEST_BROWSER"):
            options["executable_path"] = os.environ["WEB_TEST_BROWSER"]
        self.browser = await self.runtime.chromium.launch(**options)
        self.page = await self.browser.new_page()
        await self.page.route("**/*", lambda route: route.abort())
        html = Path(__file__).resolve().parents[1] / "mediad/webclient/index.html"
        await self.page.set_content(html.read_text(encoding="utf-8"))
        await self.page.evaluate("""() => {
          window.calls = []; window.sent = [];
          window.health = {healthy: true, imu: {ready: true}};
          window.models = {stand: 'standup.onnx'};
          window.enableResult = {accepted: true};
          window.realCall = call; window.realTell = tell;
          call = async (method, params = {}) => {
            window.calls.push({method, params});
            if (method === 'robot.health') return window.health;
            if (method === 'robot.subscribe') return window.models;
            return method === 'robot.enable' ? window.enableResult : {accepted: true};
          };
          tell = (method, params) => window.sent.push({method, params});
        }""")

    async def asyncTearDown(self):
        await self.browser.close()
        await self.runtime.stop()

    async def start(self, index=0):
        await self.page.locator("button[data-stand-up]").nth(index).click()
        await self.page.wait_for_function("window.calls.some(c => c.method === 'robot.enable')")

    async def complete(self):
        await self.page.evaluate("onState({policy: 'standup'}); onState({policy: 'stand'})")

    async def mock_modes(self):
        await self.page.evaluate("""() => {
          open = () => true;
          window.driveMode = 'walk';
          window.modeResult = {accepted:true};
          window.models.walk = 'rollerswalk_v1.0.onnx';
          const original = call;
          call = async (method, params = {}) => {
            if (method === 'robot.mode') return {mode:window.driveMode, switching:window.modeSwitching};
            if (method === 'robot.setMode') {
              window.calls.push({method, params});
              return window.modeResult;
            }
            return original(method, params);
          };
        }""")
        await self.page.evaluate('poll()')

    async def test_extra_motion_buttons_send_rpcs_keep_alive_and_stop(self):
        await self.mock_modes()
        await self.page.evaluate("""() => {
          setMotionModels({handstand: 'handstand.onnx', hop_stable: 'hop_stable.onnx'});
          window.idle = () => onState({policy: 'stand', safety: {gravity: [0, 0, -1]}, move: {applied: [0, 0, 0]}});
          window.idle();
        }""")
        await self.page.locator('[data-motion="handstand"]').click()
        await self.page.wait_for_function("window.calls.some(c => c.method === 'robot.do')")
        self.assertEqual(await self.page.evaluate("window.calls.filter(c => ['robot.move', 'robot.do'].includes(c.method))"), [
            {"method": "robot.move", "params": {"vx": 0, "vy": 0, "vyaw": 0}},
            {"method": "robot.do", "params": {"skill": "handstand"}},
        ])
        await self.page.evaluate("onState({policy: 'handstand_setup'})")
        self.assertIn("翻转鸭子", await self.page.locator('#motion-status').text_content())
        await self.page.wait_for_function("window.sent.some(c => c.method === 'robot.move')")
        await self.page.locator('#stop-motion').click()
        self.assertTrue(await self.page.evaluate("window.calls.some(c => c.method === 'robot.stop')"))
        self.assertFalse(await self.page.evaluate("Boolean(extraMotion)"))
        sent = await self.page.evaluate("window.sent.length")
        await self.page.wait_for_timeout(220)
        self.assertEqual(await self.page.evaluate("window.sent.length"), sent)

        await self.page.evaluate("window.idle()")
        await self.page.locator('[data-motion="hop_stable"]').click()
        await self.page.wait_for_function("window.calls.some(c => c.params.skill === 'hop_stable')")
        await self.page.evaluate("onState({policy: 'hop_stable'}); window.idle()")
        self.assertIn("动作已结束", await self.page.locator('#motion-status').text_content())
        self.assertTrue(await self.page.locator('#stop-motion').is_disabled())

    async def test_extra_motion_requires_a_model_and_stationary_policy(self):
        await self.mock_modes()
        button = self.page.locator('[data-motion="hop_stable"]')
        self.assertTrue(await button.is_disabled())
        await self.page.evaluate("""() => {
          setMotionModels({hop_stable: 'hop_stable.onnx'});
          onState({policy: 'walk', safety: {gravity: [0, 0, -1]}, move: {applied: [0.3, 0, 0]}});
        }""")
        await button.click()
        self.assertIn("原地站稳", await self.page.locator('#motion-status').text_content())
        await self.page.evaluate("onState({policy: 'stand', safety: {gravity: [0, 0, -0.5]}, move: {applied: [0, 0, 0]}})")
        await button.click()
        self.assertIn("原地站稳", await self.page.locator('#motion-status').text_content())
        self.assertFalse(await self.page.evaluate("window.calls.some(c => c.method === 'robot.do')"))

        await self.page.evaluate("onState({policy: 'stand', safety: {gravity: [0, 0, -1]}, move: {applied: [0, 0, 0]}})")
        await button.click()
        await self.page.wait_for_function("window.calls.some(c => c.params.skill === 'hop_stable')")
        await self.page.evaluate("onState({policy: 'hop_stable'}); motionState.received -= 2000")
        await self.page.wait_for_function("!extraMotion")
        self.assertIn("状态已过期", await self.page.locator('#motion-status').text_content())
        self.assertTrue(await self.page.evaluate("window.calls.some(c => c.method === 'robot.stop')"))

    async def test_mode_switch_waits_for_actual_mode_and_clears_motion(self):
        await self.mock_modes()
        await self.page.evaluate("keys.add('w'); twist.vx = padTwist.vx = 0.3; sending = looking = true")
        await self.page.locator('[data-drive-mode="roller"]').click()
        await self.page.wait_for_function("window.calls.some(c => c.method === 'robot.setMode')")
        self.assertEqual(await self.page.evaluate('window.calls.filter(c => ["robot.stop", "robot.setMode"].includes(c.method))'), [
            {"method": "robot.stop", "params": {}},
            {"method": "robot.setMode", "params": {"mode": "roller"}},
        ])
        self.assertIn('等待模型加载', await self.page.locator('#drive-mode-status').text_content())
        await self.page.keyboard.press('w')
        await self.page.evaluate("setDriveMode('walk'); standUp(); document.getElementById('do').click()")
        self.assertEqual(await self.page.evaluate('[twist.vx, padTwist.vx, keys.size, sending, looking]'), [0, 0, 0, False, False])
        self.assertEqual(await self.page.evaluate('window.calls.filter(c => c.method === "robot.setMode").length'), 1)
        self.assertFalse(await self.page.evaluate('window.calls.some(c => ["robot.enable", "robot.do"].includes(c.method))'))
        await self.page.evaluate("window.driveMode = 'roller'")
        await self.page.wait_for_function('!modeSwitchPending')
        self.assertIn('已切换到轮滑（rollers），ONNX=rollerswalk_v1.0.onnx', await self.page.locator('#drive-mode-status').text_content())
        self.assertEqual(await self.page.locator('#t-mode').text_content(), 'roller')
        await self.page.evaluate('poll()')
        await self.page.locator('[data-drive-mode="walk"]').click()
        await self.page.evaluate("window.models.walk = 'walk_v2.9.onnx'; window.driveMode = 'walk'")
        await self.page.wait_for_function('!modeSwitchPending')
        self.assertIn('已切换到步行，ONNX=walk_v2.9.onnx', await self.page.locator('#drive-mode-status').text_content())

    async def test_mode_refusal_and_load_failure_do_not_report_success(self):
        await self.mock_modes()
        await self.page.evaluate("window.modeResult = {accepted:false, reason:'busy'}")
        await self.page.locator('[data-drive-mode="roller"]').click()
        self.assertIn('busy', await self.page.locator('#drive-mode-status').text_content())
        await self.page.evaluate("window.modeResult = {accepted:true}; window.health = {healthy:false, reason:'policy unavailable: rollerswalk_v1.0.onnx missing'}")
        await self.page.locator('[data-drive-mode="roller"]').click()
        self.assertIn('onnx missing', await self.page.locator('#drive-mode-status').text_content())
        self.assertNotIn('已切换到', await self.page.locator('#drive-mode-status').text_content())
        self.assertEqual(await self.page.evaluate('window.calls.filter(c => c.method === "robot.setMode").length'), 2)

    async def test_stale_health_is_ignored_while_mode_is_loading(self):
        await self.mock_modes()
        await self.page.evaluate("window.modeSwitching = true; window.health = {healthy:false, reason:'policy unavailable: stale error'}")
        before = await self.page.evaluate('window.calls.filter(c => c.method === "robot.health").length')
        await self.page.locator('[data-drive-mode="roller"]').click()
        await self.page.wait_for_function("window.calls.some(c => c.method === 'robot.setMode')")
        await self.page.wait_for_timeout(250)
        self.assertTrue(await self.page.evaluate('modeSwitchPending'))
        self.assertEqual(await self.page.evaluate('window.calls.filter(c => c.method === "robot.health").length'), before)
        await self.page.evaluate("window.driveMode = 'roller'; window.modeSwitching = false; window.health = {healthy:true}")
        await self.page.wait_for_function('!modeSwitchPending')
        self.assertIn('已切换到轮滑', await self.page.locator('#drive-mode-status').text_content())

    async def test_unavailable_current_mode_can_reload_without_premature_success(self):
        await self.mock_modes()
        await self.page.evaluate("window.health = {healthy:false, reason:'policy unavailable: failed roller load'}; window.modeSwitching = false")
        await self.page.evaluate('poll()')
        button = self.page.locator('[data-drive-mode="walk"]')
        self.assertTrue(await button.is_enabled())
        await self.page.evaluate("window.modeSwitching = true")
        await button.click()
        await self.page.wait_for_function("window.calls.some(c => c.method === 'robot.setMode')")
        await self.page.wait_for_timeout(250)
        self.assertTrue(await self.page.evaluate('modeSwitchPending'))
        self.assertNotIn('已切换到', await self.page.locator('#drive-mode-status').text_content())
        await self.page.evaluate("window.modeSwitching = false; window.health = {healthy:true}; window.models.walk = 'walk_v2.9.onnx'")
        await self.page.wait_for_function('!modeSwitchPending')
        self.assertIn('已切换到步行，ONNX=walk_v2.9.onnx', await self.page.locator('#drive-mode-status').text_content())
        self.assertEqual(await self.page.evaluate('window.calls.filter(c => c.method === "robot.setMode")'), [
            {"method": "robot.setMode", "params": {"mode": "walk"}},
        ])

    async def test_disconnect_cancels_mode_confirmation_without_retry(self):
        await self.mock_modes()
        await self.page.locator('[data-drive-mode="roller"]').click()
        await self.page.wait_for_function("window.calls.some(c => c.method === 'robot.setMode')")
        await self.page.evaluate("stopTelemetry(); window.driveMode = 'roller'")
        await self.page.wait_for_timeout(250)
        self.assertIn('无法确认模式切换结果', await self.page.locator('#drive-mode-status').text_content())
        self.assertEqual(await self.page.evaluate('window.calls.filter(c => c.method === "robot.setMode").length'), 1)

    async def test_mode_timeout_is_visible_without_retry(self):
        await self.mock_modes()
        await self.page.evaluate("""() => {
          let clock = 0;
          performance.now = () => { clock += 21000; return clock; };
        }""")
        await self.page.locator('[data-drive-mode="roller"]').click()
        await self.page.wait_for_function('!modeSwitchPending')
        self.assertIn('未确认模式切换完成', await self.page.locator('#drive-mode-status').text_content())
        self.assertEqual(await self.page.evaluate('window.calls.filter(c => c.method === "robot.setMode").length'), 1)

    async def test_enable_requests_explicit_standup(self):
        await self.start()
        command = await self.page.evaluate("window.calls.filter(c => c.method === 'robot.enable').at(-1)")
        self.assertEqual(command["params"], {"on": True, "toggle": False, "stand_up": True, "ignore_protection": True})
        self.assertNotIn("robot.init", await self.page.evaluate("window.calls.map(c => c.method)"))
        delay = await self.page.evaluate("""() => {
          const original = window.setTimeout;
          let delay;
          window.setTimeout = (callback, ms) => { delay = ms; return original(callback, ms); };
          try {
            onState({policy: 'held', safety: {fall: {recovery_active: true, recovery_remaining_s: 18.5}}});
          } finally {
            window.setTimeout = original;
          }
          return delay;
        }""")
        self.assertEqual(delay, 20500)
        self.assertIn("剩余 18.5 秒", await self.page.locator("#standup-status").text_content())
        await self.complete()
        self.assertIn("起身完成", await self.page.locator("#standup-status").text_content())

    async def mock_restart(self):
        await self.page.evaluate("""() => {
          window.restartWire = []; window.closedSessions = [];
          window.restartResult = {accepted:true};
          call = window.realCall; tell = window.realTell;
          window.connectRestartControl = () => {
            control = {readyState:'open', send:line => {
              const request = JSON.parse(line); window.restartWire.push(request);
              const reply = () => onControl(JSON.stringify({jsonrpc:'2.0', id:request.id,
                ...(window.restartError ? {error:window.restartError} : {result:window.restartResult})}));
              if (window.delayRestart) window.finishRestart = reply;
              else queueMicrotask(reply);
            }, close:() => window.closedSessions.push('control')};
            pc = {close:() => window.closedSessions.push('peer')};
            ws = {close:() => window.closedSessions.push('signalling')};
          };
          window.connectRestartControl();
          window.httpMutations = [];
          const originalFetch = fetch;
          fetch = (url, options) => {
            if (options?.method && options.method !== 'GET') window.httpMutations.push(url);
            return originalFetch(url, options);
          };
        }""")

    async def test_init_sends_json_rpc_without_requiring_healthy_hardware(self):
        await self.mock_restart()
        for health in ({"healthy": False, "reason": "servo bus failed"},
                       {"healthy": False, "imu": {"ready": False}},
                       {"healthy": True, "imu": {"ready": True}}):
            await self.page.evaluate("health => window.health = health", health)
            await self.page.evaluate('window.connectRestartControl()')
            await self.page.locator('#restart-robot').click()
            self.assertIn('重启请求已提交', await self.page.locator('#restart-status').text_content())
        self.assertEqual(await self.page.evaluate('window.restartWire'), [
            {"jsonrpc": "2.0", "id": n, "method": "system.restartRobot", "params": {}} for n in (1, 2, 3)])
        self.assertEqual(await self.page.evaluate('window.calls'), [])
        self.assertEqual(await self.page.evaluate('window.httpMutations'), [])
        self.assertTrue(await self.page.locator('button[data-stand-up]').is_enabled())

    async def test_restart_failure_and_old_server_are_visible_and_retryable(self):
        await self.mock_restart()
        await self.page.evaluate("window.restartError={code:-32603,message:'configd unavailable'}")
        await self.page.locator('#restart-robot').click()
        self.assertIn('configd unavailable', await self.page.locator('#restart-status').text_content())
        self.assertTrue(await self.page.locator('#restart-robot').is_enabled())
        await self.page.evaluate("window.connectRestartControl(); window.restartError={code:-32601,message:'method not found'}")
        await self.page.locator('#restart-robot').click()
        self.assertIn('更新 mediad', await self.page.locator('#restart-status').text_content())
        await self.page.evaluate("window.connectRestartControl(); window.restartError=null; window.restartResult={accepted:false,reason:'restart refused'}")
        await self.page.locator('#restart-robot').click()
        self.assertIn('restart refused', await self.page.locator('#restart-status').text_content())
        self.assertEqual(await self.page.evaluate('window.restartWire.length'), 3)
        self.assertEqual(await self.page.evaluate('window.httpMutations'), [])

    async def test_restart_requires_control_channel_without_http_fallback(self):
        await self.mock_restart()
        await self.page.evaluate('control = null')
        await self.page.locator('#restart-robot').click()
        self.assertIn('控制通道未连接', await self.page.locator('#restart-status').text_content())
        self.assertEqual(await self.page.evaluate('[window.restartWire, window.httpMutations, window.closedSessions]'), [[], [], []])

    async def test_restart_timeout_is_unknown_and_not_retried(self):
        await self.mock_restart()
        await self.page.evaluate("""() => {
          window.delayRestart = true;
          const original = setTimeout;
          setTimeout = (callback, ms) => original(callback, ms === 10000 ? 25 : ms);
        }""")
        await self.page.locator('#restart-robot').click()
        await self.page.wait_for_function('!restartPending')
        self.assertIn('结果未知', await self.page.locator('#restart-status').text_content())
        self.assertEqual(await self.page.evaluate('window.restartWire.length'), 1)
        self.assertEqual(await self.page.evaluate('window.httpMutations'), [])

    async def test_restart_cancels_inflight_standup_and_clears_held_controls(self):
        await self.mock_restart()
        await self.page.evaluate("""() => {
          window.delayRestart = true;
          const original = call;
          call = (method, params) => method === 'robot.health'
            ? new Promise(resolve => window.finishHealth = resolve) : original(method, params);
        }""")
        await self.page.locator('button[data-stand-up]').click()
        await self.page.evaluate("keys.add('w'); twist.vx = padTwist.vx = 0.3; sending = looking = true")
        await self.page.locator('#restart-robot').click()
        await self.page.evaluate('restartRobot(); standUp(); window.finishHealth(window.health)')
        await self.page.keyboard.press('w')
        self.assertEqual(await self.page.evaluate('window.restartWire.length'), 1)
        self.assertFalse(await self.page.evaluate("window.calls.some(c => c.method === 'robot.enable')"))
        self.assertEqual(await self.page.evaluate('[twist.vx, padTwist.vx, keys.size, sending, looking]'), [0, 0, 0, False, False])
        self.assertTrue(await self.page.locator('#connect').is_disabled())
        await self.page.evaluate('window.finishRestart()')
        await self.page.wait_for_function('!restartPending')
        self.assertTrue(await self.page.locator('#connect').is_enabled())

    async def test_restart_waits_for_rpc_reply_before_closing_and_blocks_other_writes(self):
        await self.mock_restart()
        await self.page.evaluate('window.delayRestart = true')
        await self.page.locator('#restart-robot').click()
        self.assertEqual(await self.page.evaluate('window.closedSessions'), [])
        await self.page.evaluate("""async () => {
          tell('robot.move', {vx:0.3});
          await call('robot.mouth', {open:1}).catch(() => {});
          document.getElementById('raw').value = '{"jsonrpc":"2.0","id":99,"method":"robot.init"}';
          document.getElementById('send').click();
        }""")
        self.assertEqual(await self.page.evaluate('window.restartWire.length'), 1)
        await self.page.evaluate('window.finishRestart()')
        await self.page.wait_for_function('!restartPending')
        self.assertEqual(await self.page.evaluate('window.closedSessions'), ['control', 'peer', 'signalling'])
        self.assertEqual(await self.page.evaluate('window.httpMutations'), [])

    async def test_unready_imu_does_not_enable(self):
        await self.page.evaluate("window.health.imu.ready = false")
        await self.page.locator("button[data-stand-up]").first.click()
        self.assertFalse(await self.page.evaluate("window.calls.some(c => c.method === 'robot.enable')"))
        self.assertIn("IMU", await self.page.locator("#standup-status").text_content())

    async def test_missing_model_does_not_enable(self):
        await self.page.evaluate("window.models = {}")
        await self.page.locator("button[data-stand-up]").first.click()
        self.assertFalse(await self.page.evaluate("window.calls.some(c => c.method === 'robot.enable')"))
        self.assertIn("未配置", await self.page.locator("#standup-status").text_content())

    async def test_refusal_is_visible_and_allows_manual_retry(self):
        await self.page.evaluate("window.enableResult = {accepted:false, reason:'overcurrent protection latched'}")
        await self.start()
        self.assertIn("overcurrent", await self.page.locator("#standup-status").text_content())
        self.assertTrue(await self.page.locator("button[data-stand-up]").first.is_enabled())

    async def test_no_duplicate_or_stale_direction_during_recovery(self):
        await self.page.evaluate("keys.add('w'); refreshTwist()")
        await self.start()
        await self.page.evaluate("window.sent = []")
        await self.page.evaluate("standUp()")
        await self.page.keyboard.down("w")
        await self.page.wait_for_timeout(150)
        self.assertEqual(await self.page.evaluate("window.calls.filter(c => c.method === 'robot.enable').length"), 1)
        self.assertEqual(await self.page.evaluate("window.sent.length"), 0)
        await self.complete()
        self.assertEqual(await self.page.evaluate("[twist.vx, padTwist.vx, keys.size]"), [0, 0, 0])
        await self.page.keyboard.up("w")

    async def test_fault_after_start_is_not_reported_as_success(self):
        await self.start()
        await self.page.evaluate("onState({policy:'standup'}); onState({policy:'protection'})")
        self.assertIn("起身失败", await self.page.locator("#standup-status").text_content())

    async def test_cancelled_request_cannot_resume_during_new_attempt(self):
        await self.page.evaluate("""() => {
          window.healthReplies = [];
          const original = call;
          call = (method, params) => method === 'robot.health'
            ? new Promise(resolve => window.healthReplies.push(resolve)) : original(method, params);
        }""")
        await self.page.locator("button[data-stand-up]").first.click()
        await self.page.locator('[data-call="robot.relax"]').click()
        await self.page.locator("button[data-stand-up]").last.click()
        await self.page.evaluate("window.healthReplies.shift()(window.health)")
        self.assertFalse(await self.page.evaluate("window.calls.some(c => c.method === 'robot.enable')"))
        await self.page.evaluate("window.healthReplies.shift()(window.health)")
        await self.page.wait_for_function("window.calls.some(c => c.method === 'robot.enable')")
        self.assertEqual(await self.page.evaluate("window.calls.filter(c => c.method === 'robot.enable').length"), 1)

    async def test_disconnect_does_not_report_completed_or_auto_retry(self):
        await self.start()
        await self.page.evaluate("stopTelemetry(); onState({policy:'stand'})")
        self.assertIn("连接已断开", await self.page.locator("#standup-status").text_content())
        self.assertEqual(await self.page.evaluate("window.calls.filter(c => c.method === 'robot.enable').length"), 1)

    async def mock_features(self):
        await self.page.evaluate("""() => {
          open = () => true;
          window.speechFeature = {accepted:true, available:true, enabled:false, state:'off', reason:'已关闭'};
          const original = call;
          call = async (method, params = {}) => {
            if (method === 'robot.speech') {
              window.calls.push({method, params});
              if (params.enabled !== undefined) Object.assign(window.speechFeature,
                {enabled:params.enabled, state:params.enabled ? 'starting' : 'off'});
              return {...window.speechFeature};
            }
            if (method === 'robot.vision') return {accepted:true, available:false, enabled:false, state:'reserved', reason:'尚未接入'};
            return original(method, params);
          };
        }""")
        await self.page.evaluate("pollFeatures()")

    async def test_speech_switch_sends_explicit_on_then_off(self):
        await self.mock_features()
        button = self.page.locator('#speech-switch')
        await button.click()
        self.assertIn('关闭', await button.text_content())
        self.assertIn('启动中', await self.page.locator('#speech-status').text_content())
        await button.click()
        values = await self.page.evaluate("window.calls.filter(c => c.method === 'robot.speech' && c.params.enabled !== undefined).map(c => c.params.enabled)")
        self.assertEqual(values, [True, False])
        self.assertFalse(await self.page.evaluate("window.calls.some(c => c.method === 'robot.enable')"))

    async def test_reserved_vision_and_missing_speech_are_disabled(self):
        await self.mock_features()
        self.assertTrue(await self.page.locator('#vision-switch').is_disabled())
        self.assertIn('预留', await self.page.locator('#vision-status').text_content())
        await self.page.evaluate("window.speechFeature.available=false; pollFeatures()")
        self.assertTrue(await self.page.locator('#speech-switch').is_disabled())

    async def test_speech_fault_is_shown_and_can_be_retried(self):
        await self.mock_features()
        await self.page.locator('#speech-switch').click()
        await self.page.evaluate("Object.assign(window.speechFeature, {enabled:false,state:'error',reason:'麦克风无法打开'}); pollFeatures()")
        self.assertIn('麦克风无法打开', await self.page.locator('#speech-status').text_content())
        self.assertTrue(await self.page.locator('#speech-switch').is_enabled())

    async def test_late_feature_reply_cannot_reenable_after_disconnect(self):
        await self.mock_features()
        await self.page.evaluate("() => { call = () => new Promise(resolve => window.featureReply = resolve); }")
        await self.page.locator('#speech-switch').click()
        self.assertTrue(await self.page.locator('#speech-switch').is_disabled())
        await self.page.evaluate("open = () => false; stopTelemetry(); window.featureReply({accepted:true,available:true,enabled:true,state:'on'})")
        self.assertTrue(await self.page.locator('#speech-switch').is_disabled())
        self.assertIn('连接已断开', await self.page.locator('#speech-status').text_content())


if __name__ == "__main__":
    unittest.main()
