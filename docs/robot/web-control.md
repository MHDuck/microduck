# 网页端控制完整指南

适用于本仓库 master 的 duck console，更新于 2026-11-17。下文以机器人地址 `192.168.3.127` 为例；请使用机器人的实际 IP。

## 1. 打开网页并连接

1. 电脑或手机与机器人连接同一局域网。
2. 使用 Edge / Chrome 打开 `http://192.168.3.127:8080/`。更新程序后先按 **Ctrl+F5** 强制刷新。
3. 点击 **connect**，等待顶部同时显示 **connected** 和 **control open**。
4. 确认 TELEMETRY 持续更新，HEALTH 正常，IMU 就绪。
5. 给机器人留出起身空间，准备好支撑，再点击 **enable · 起身**。
6. 等待“起身完成，可以行走”，再操作方向键或屏幕摇杆。需要取消并卸力时按 **relax**。

**无需运行 `sudo python3 /opt/robot/daemon/current/scripts/keyboard-control.py`。**
网页自身就是控制客户端；该脚本是另一套键盘客户端，同时运行可能产生相互覆盖的指令。
网页由 `mediad` 提供，执行动作的是 `robotd`。

## 2. 为什么网页能打开、连接后却不能控制

链路分为三层，前一层成功不代表后一层成功：

```text
浏览器 -- HTTP :8080 --> mediad 提供网页
浏览器 -- WebSocket :8443 --> 信令服务：发现 producer、交换 SDP/ICE
浏览器 == WebRTC control DataChannel ==> mediad --> /run/robotd.sock --> robotd --> 舵机
```

| 网页显示 | 含义与处理 |
|---|---|
| `no producer` | 信令服务在线，但未发现媒体生产者；检查 mediad 启动日志，等其就绪后 disconnect / connect |
| `no control channel` | 尚未建立 WebRTC 控制通道；先 connect，再发送动作或初始化请求 |
| `connected`，但没有 `control open` | WebRTC 已连接，命令通道还未打开；展开 CONSOLE 查看错误 |
| `control open`，HEALTH 异常 | 命令通路已通，需要查看 robotd、IMU、舵机通信或模型错误 |
| `control open`，POLICY 为 `protection` | 机器人处于保护锁定；单纯扶正不会清除已有锁定 |
| 点击起身后一直没有 `standup` | 请求可能已排队，但控制循环随后因传感器、模型或关机状态拒绝；查看 robotd 日志 |

最初截图中的 `no producer` / `no control channel` 表示当时还没有可用的控制通道。
后续出现 `connected` 仍应继续确认 `control open`、HEALTH 和 POLICY。

## 3. 起身与初始化

**初始化 · 重启 robotd** 始终请求重启 `robotd.service`，不限于 IMU 故障，也不要求 robotd 正常应答。请先支撑好机器人并建立 WebRTC 控制连接；点击后网页清除本页的旧控制输入，沿用与起身相同的 `control` DataChannel 发送下面的 JSON-RPC，由 mediad 转发给 configd，再由 configd 向 systemd 提交重启。收到回复或请求失败后，网页断开旧控制连接。此操作不发送起身指令，也不重启整机。

```json
{"jsonrpc":"2.0","id":1,"method":"system.restartRobot","params":{}}
```

客户端使用独立请求 ID 关联响应。成功响应为 `{"jsonrpc":"2.0","id":1,"result":{"accepted":true}}`；失败读取 JSON-RPC 的 `error`。重启仅使用 WebRTC JSON-RPC，不提供 HTTP 重启入口或回退。

“重启请求已提交”表示 systemd 已接受请求，不代表服务或硬件已恢复。稍候重新 **connect**，检查硬件诊断、HEALTH 和 IMU，再按 **enable · 起身**。接口失败或超时会显示原因，超时不会自动重试；先检查服务状态再决定是否重试。IMU、供电或总线等持续故障仍需排除。

此功能需要同时更新 `mediad`、`configd` 及 `configd.service`（允许 mediad 用户调用配置写接口），修改 unit 后执行 `systemctl daemon-reload`。无需为此修改 robotd 的控制逻辑。页面和 configd 版本不匹配时会显示不支持或调用失败。

旧版 `xh_push.sh` 只更新 `robotd`、`mediad`、`padd`，会遗漏此次功能所需的 `configd`。如果上传后仍提示“不支持 `system.restartRobot`”，请使用当前仓库执行 `./xh_push.sh --build <用户@板子IP>`；现在会同时构建、上传、校验 `configd` 及服务配置，并在恢复 mediad 之前重启 configd。完成后按 Ctrl+F5 刷新网页并重新 connect。

**enable · 起身** 检查 `robot.health` 和 `robot.subscribe` 返回的 StandUp 模型，清零旧运动指令，再发送一次显式起身请求。

```json
{"jsonrpc":"2.0","id":101,"method":"robot.enable","params":{"on":true,"stand_up":true}}
```

这是会让机器人运动的请求。一般直接使用按钮即可；需要调试协议时，可把完整 JSON 放入网页底部 **CONSOLE → raw** 输入框，点击 **send**。

本次请求的规则：

- 直接调用配置的 `policy.stand` 模型；不先经过 HOME 或 SitStand，不需要重启 robotd。
- 起身时清除已有的倒地／软件过流锁定，由起身计时决定自动卸力。低电量自动关机在起身结束后处理。
- 手动和自动起身的最长时间均由 `[safety].auto_standup_timeout_s` 设置。新鲜 IMU 样本满足重力 `z < -0.9`、角速度模长 `< 1 rad/s` 累计达到 500 ms 后判定完成。重复样本暂停累计，新鲜的不稳定样本或 IMU 未就绪会清零。
- 完成、取消或超时后恢复常规保护。未站稳到期会锁定并请求卸力，人工 **relax** 可以中途取消并请求卸力。
- 起身期间速度归零，网页暂不发送摇杆、方向键和视线拖动指令；连续重复点击不会延长恢复时间。
- 起身计时由 robotd 管理，页面关闭或断网后计时继续。起身完成后，即使仍由同一个模型保持站姿，常规保护也已恢复。

起身期间暂缓倒地锁定和软件过流检测。模型加载、传感器读取、IMU 就绪以及舵机目标的有限性和编码范围检查仍然生效。舵机继续执行自身的硬件保护。

`robotd` 统一处理显式起身请求：`on=true`、`toggle=false`（可省略）、`stand_up=true` 时，
始终按 `ignore_protection=true` 执行，与使用网页或其他客户端无关。省略 `ignore_protection`
或显式填写 `false` 都不会保留本次恢复中的倒地／软件过流保护；该字段仅为旧客户端兼容保留。
自动倒地恢复使用同一个起身窗口，普通使能继续使用常规保护。
键盘 Enter 原有的重启服务流程与网页请求不同，但使用同一个 StandUp 起身模型。

协议原有的 `robot.init` 仍是原有初始化动作；网页的“初始化”按钮现用于重启服务，不调用 `robot.init`。

## 4. 日常控制

| 操作 | 效果 |
|---|---|
| W / S | 前进 / 后退 |
| A / D | 左右平移 |
| Q / E | 原地转向 |
| 方向键 | 前后移动、左右转向 |
| FORWARD · STRAFE 摇杆 | 前后和横向运动 |
| TURN 摇杆 | 转向 |
| 视频画面拖动 | 请求机器人朝对应方向看 |
| enable · 起身 | 单次 StandUp 起身，使用上一节的临时豁免 |
| 初始化 · 重启 robotd | 请求重启 robotd，之后重新连接并检查状态 |
| stop | 清零运动意图，保留策略控制；不是卸力或物理急停，也不取消 StandUp |
| relax | 取消动作并请求卸力 |
| shutdown | 坐下并关机 |
| DO 下拉框 + do | 发起一次技能，需对应模型已加载 |
| SOUND 下拉框 + play | 播放声音；wheee 使用按住播放的方式 |

最大输入速度为 0.3 m/s，转速为 1.5 rad/s。持续运动指令以 10 Hz 发送；默认 500 ms 收不到新运动指令时，机器人会将速度归零。这个机制不会切断舵机电源。
在输入框内输入文本时，方向键盘控制不会接管按键。

## 5. 语音识别开关和视觉预留

连接后，在“语音与视觉”区域点击 **开启语音识别**。这是机器人上的麦克风，浏览器无需申请麦克风权限。
状态由机器人返回，依次显示“启动中”“已开启”；启动失败会显示原因。点击 **关闭语音识别** 会结束识别、录音进程，并取消仍由语音控制的运动。

首次加载语音模型最多等待 **90 秒**，收到真实音频心跳后才显示已开启；启动时请勿反复切换开关。录音就绪后的音频心跳期限仍为 **0.8 秒**，没有随启动等待延长。
若报“语音模型启动超时”，先查看 `sudo journalctl -u robotd -n 100 --no-pager`，检查模型加载、麦克风及 CPU 散热。旧版适配器只等 20 秒，在 192.168.3.130 上模型加载实测约 33.4 秒，会被误判为启动失败；此修复需更新 robotd。

- 单独开启语音不会使能电机或起身。先手动完成 StandUp，再说“前进、后退、停止、坐下、起来”。
- 前进 / 后退为 ±0.10 m/s，最多持续 3 秒；起步、换向和坐下仍需满足原有的零速等待与姿态检查。
- 网页、手柄或键盘的手动运动／姿态指令优先，接管后不会被旧语音请求覆盖。
- 识别进程退出、音频心跳中断或机器人状态过期后，不继续执行语音运动。
- robotd 重启后默认关闭语音；刷新网页、换浏览器或断开网页不会改变已经设置的语音开关，重新连接可读取当前状态。
- 不要同时运行键盘 `--speech on`：它与网页后台会争用同一个麦克风。H 行走发声和声音播放不是这个开关控制的功能。

环境仍使用 `/home/radxa/microduck-speech/current`；未安装时按钮显示不可用，需要按 [语音部署说明](../../speech/README.md) 安装。
适配器编译进 robotd，不需要启动键盘程序，也不新增常驻 systemd 服务。

### 机器人端协议

```json
{"jsonrpc":"2.0","id":401,"method":"robot.speech","params":{}}
{"jsonrpc":"2.0","id":402,"method":"robot.speech","params":{"enabled":true}}
{"jsonrpc":"2.0","id":403,"method":"robot.speech","params":{"enabled":false}}
{"jsonrpc":"2.0","id":404,"method":"robot.vision","params":{}}
```

`{}` 只查询；`enabled` 必须是布尔值。回复字段为 `accepted`、`available`、`enabled`、`state`、`reason`。
`state` 为 `off / starting / on / error / reserved`；开启请求被受理后，需继续查询直到 `on`，不能把 `starting` 当作已经录音就绪。
重复设置同一开关状态不会重复启动进程。

**视觉识别目前仅预留。** 网页按钮禁用并显示预留状态；机器人端 `robot.vision` 查询返回 `available=false`、`enabled=false`、`state=reserved`，请求开启返回 `accepted=false`。关闭请求可成功保持关闭。
该预留接口尚未控制 mediad 原有的鸭子检测管线，也不会让摄像头联动电机。

两个方法由 robotd 提供，可通过网页 WebRTC 或本机 Unix socket 调用；BLE 暂不开放。新版协议为 API v19，需同步更新 robotd 和 mediad。

## 6. 查看状态、日志和故障

展开网页底部 **CONSOLE**，可以看到请求、拒绝原因和连接日志。常用只读请求：

```json
{"jsonrpc":"2.0","id":201,"method":"robot.health","params":{}}
{"jsonrpc":"2.0","id":202,"method":"robot.subscribe","params":{"hz":2}}
{"jsonrpc":"2.0","id":203,"method":"system.info","params":{}}
```

每次发送一行，并使用不同的 id。`robot.subscribe` 的响应包含模型名称，后续 `robot.state` 通知包含策略、运动和保护状态。
`accepted=true` 代表请求已受理，不代表机器人已经站起来；应观察 `standup → stand` 和完成提示。
页面收到起身状态后，按 robotd 上报的剩余时间等待结果。缺少此字段时，页面最多等待 14 秒后显示提示。

通过 SSH 排查：

```bash
ssh radxa@192.168.3.127
systemctl is-active robotd mediad
sudo journalctl -u robotd -u mediad -n 120 --no-pager
sudo journalctl -u robotd -f
sudo ss -lntp | grep -E ':8080|:8443'
readlink -f /opt/robot/daemon/current
```

重点日志：

| 日志或提示 | 检查内容 |
|---|---|
| `stand-up recovery started`，`timeout_ms` | 本次手动起身开始，日志给出最长时间 |
| `stand-up recovery ended` | 起身阶段结束，保护豁免已关闭；看 complete / cancelled 字段 |
| `stand-up timed out; cutting torque` | 起身到期仍未满足站稳条件，已经请求卸力 |
| `stand-up refused` | 看 reason；请求受理后仍可能被控制循环拒绝 |
| `stand-up requires fresh sensors and a ready IMU` | 先解决 IMU 或舵机读取问题 |
| `no stand-up policy loaded` | 检查当前模式、policy.stand 路径和 ONNX 加载日志 |
| `unknown field ignore_protection` | mediad 与 robotd 版本不匹配，需要一起更新 |
| `overcurrent protection latched` | 普通控制或恢复完成后触发了软件过流；结合电流和实际负载排查 |
| `servo 15 did not answer ping` | 本机嘴部实际为 ID 34；检查是否仍在运行错误使用 ID 15 的旧 robotd |
| 旧版 `no robot on the motor bus after ... attempts` | 主板尚未完成第一次有效回读。可能出在串口、初始化或整组读取阶段。请保存 APP 故障卡片及主板版本 |

只显示旧的 enable / init 文案时，先 Ctrl+F5；仍旧则检查是否部署了新 mediad。
网页 HTML 编译进 mediad，单独修改板上的 HTML 文件不会更新服务提供的页面。

### servo-web 正常，但 robotd 找不到舵机

主板 0.10.12 可直接在 APP 或 8080 网页的“硬件状态 / 故障”查看原因。能定位时会显示具体舵机 ID、关节名称和异常详情。读取失败会自动重试，持续异常时可把完整卡片截图发给售后。普通用户无需登录主板或启动调试台。

飞特总线发出一次同步读请求后，主板按应答中的 ID 归位，允许回包顺序改变。收到全部 15 颗且校验、长度和位置都有效时才采用这一组数据。逐颗复查的读数只用于诊断。若应答级别为 0，启动时会在确认卸力后恢复应答并核对写保护。持续异常时请勿强扳关节或自行校零。

2026-10-31 在 `192.168.3.127` 实测：servo-web 的 `/api/info` 返回 `fake=false`，在线列表为 `10–14`、`20–24`、`30–34`；WebSocket 状态流也读到了这 15 颗舵机的位置、电压和温度，嘴部 ID 34 正常应答。故障版本的 robotd 却把嘴部 ID 写成 15，初始化逐颗 ping 时停在这里，尚未进入 StandUp。**15 是舵机数量，不是嘴部总线地址。** 修复应修改 `duck-control/src/model.rs` 的 ID 映射并重新编译 robotd，无需修改实物舵机 ID、接线或起身保护。

两个网页用途不同：`8081` 是直接操作串口的 servo-web 调试台；`8080` 是通过 robotd 控制的 duck console。板上的 `servo-web.service` 与 `robotd`、`mediad`、`padd`、`tofd` 互斥，不能同时占用硬件。使用已修复的程序切回网页控制模式：

```bash
sudo systemctl stop servo-web
sudo systemctl start robotd mediad
systemctl is-active robotd mediad
sudo journalctl -u robotd -n 40 --no-pager -o cat
```

随后打开 `http://192.168.3.127:8080/`，确认健康状态正常再扶稳起身。需要回到 `8081` 调试时，先在控制页按 **relax** 并扶稳，再运行 `sudo systemctl start servo-web`；这会停止上述互斥服务。

键盘日志中的 `[27, 91, ...]` 是 journald 对含 ANSI 颜色码日志输出的 UTF-8 字节数组，并非舵机报文。新版 `keyboard-control.py` 会先解码再显示，并正确提取缺失的舵机 ID。旧脚本可先用上面的 `journalctl ... -o cat` 查看可读原文。

## 7. WebSocket client 与协议

`mediad/webclient/index.html` 就是仓库内可直接使用的客户端。
8443 端口上的 WebSocket 只用于信令，不能把上面的 `robot.enable` JSON 直接发给它控制机器人。
第三方客户端需要完成 producer 发现、SDP/ICE 协商，并接收机器人创建的 `control` DataChannel，再在通道上发送 JSON-RPC。

对应代码：

| 文件 | 作用 |
|---|---|
| `mediad/webclient/index.html` | 页面、WebSocket 信令、WebRTC、按钮和遥测 |
| `mediad/src/web.rs` | HTTP 页面服务 |
| `mediad/src/route.rs` | WebRTC 可调用的方法 |
| `duck-ipc-proto/src/lib.rs` | JSON-RPC 参数和响应定义 |
| `robotd/src/intents.rs` | 单次起身请求的传递 |
| `robotd/src/main.rs` | 动作调度、TOML 超时、完成／取消处理 |
| `duck-control/src/safety.rs` | 临时过流豁免及结束后的恢复 |

更多传输细节见 [WebRTC 协议设计](../design/remote-webrtc.md)。

### 轮滑模式测试

`deploy/robotd.toml` 中两个运动模型独立配置：

```toml
[policy]
mode = "walk"
walk = "/opt/robot/daemon/current/policies/walk_v2.14.onnx"
roller = "/opt/robot/daemon/current/policies/rollerswalk_v1.18.onnx"
```

先将新 `robotd`、`mediad`、键盘脚本、配置和模型一起部署；仅上传 ONNX 或只更新 APP
不能启用本次功能。已有板端环境可使用 `sh xh_push.sh --build <用户@地址>`，该命令会更新
配置并重启服务。APP 安装对应新版 APK；使用可选 Python 扩展服务的用户还需同步更新
`APP/board/duck_app_server.py`。

装好轮滑鞋并支撑机器人后，在 `keyboard-control.py` 长按 **M 3 秒**，或点击网页 / APP 的
**轮滑（rollers）** 按钮。客户端先停止移动，等待模式确认；完成后应显示轮滑模式，活动
运动模型为 `rollerswalk_v1.18.onnx`。再次长按 M 或点击步行可切回 `walk_v2.14.onnx`。
切换只影响本次运行，重启仍使用配置中的 `mode`。

第三方客户端在 WebRTC `control` DataChannel 上依次发送（8443 WebSocket 仅用于信令）：

```json
{"jsonrpc":"2.0","id":401,"method":"robot.stop","params":{}}
{"jsonrpc":"2.0","id":402,"method":"robot.setMode","params":{"mode":"roller"}}
{"jsonrpc":"2.0","id":403,"method":"robot.mode","params":{}}
{"jsonrpc":"2.0","id":404,"method":"robot.health","params":{}}
{"jsonrpc":"2.0","id":405,"method":"robot.subscribe","params":{"hz":2}}
```

每次等待前一个响应再继续；`accepted:true` 只表示接收请求。轮询 `robot.mode`，等待
`switching:false` 且 `mode:"roller"`，并检查 `robot.health` 无模型错误、订阅响应的
`walk` 为轮滑模型。`switching:true` 期间旧模型错误不能作为本次切换的结果。
加载失败时机器人保持 HOME，模式不会被标为切换成功；修复文件或配置后重试，或请求
`{"mode":"walk"}` 恢复步行模型。协议值保持单数 `roller`，界面名称为 rollers。

该模型已离线验证 `obs[1,61] → actions[1,14]`，嘴部不在策略动作中。此次接入沿用现有
增益与动作缩放；模型元数据标记电机配置为 `luwu`，离线推理通过不代表已验证实机稳定性。

切换时同步加载、预热模型会计入约一秒的控制频率统计窗口，因此可能出现一次
`control loop at 44.9 Hz, below the 45.0 Hz floor`。后续健康恢复时，键盘状态提示应自动恢复；
持续低频或停滞仍会报警。键盘获取新模型名称后会重新建立控制连接，避免遥测积压阻塞
WASD/QE 指令。更新脚本后需退出旧键盘进程并重新运行，已运行进程不会自动加载新文件。

## 8. 蓝牙名称和 Wi-Fi

协议支持修改机器人名称，网页 WebRTC 路由也允许 `system.setName`。例如在 raw 输入框发送：

```json
{"jsonrpc":"2.0","id":301,"method":"system.setName","params":{"name":"我的机器鸭"}}
```

`configd` 保存名称，`btd` 默认会在几秒内更新 BLE 广播名称；重新扫描蓝牙查看。
如果 btd 启动时用了 `--name` 固定名称，则该固定值优先，需要先检查启动参数。
这是机器人／BLE 广播名称，不是蓝牙手柄的名字，也不改变 IP 地址。

网页底部的 `net.connect (refused)` 是验证拒绝行为的调试按钮，**不是可用的网页配网入口**。
当前 WebRTC 允许 `net.status` / `net.scan` 查询，但拒绝 `net.connect` / `net.forget` 修改；Wi-Fi 配置应通过 BLE 客户端或机器人本机工具进行。

## 9. 编译和验证

轮滑切换需要同时更新 `robotd` 和 `mediad`（含网页资源），并同步配置、ONNX 与客户端脚本。
交叉编译：

```bash
bash build.sh -p robotd -p mediad --offline
```

输出位于 `target/native/aarch64-unknown-linux-gnu/release/`。部署前备份当前二进制，在机器人停止动作后替换并重启服务。不要通过修改全局 `fall_protection` / `overcurrent_protection` 来代替显式起身的有期限豁免。

自动测试：

```bash
cargo test --offline --locked -p duck-ipc-proto -p duck-control -p mediad -p robotd -p padd
python -m unittest scripts.test_web_console -v
```

浏览器测试需要 Playwright；`WEB_TEST_BROWSER` 可指定本机 Edge 路径。测试中的 RPC 全部被替换，网络请求被拦截，不会触碰真实机器人。
Rust 测试覆盖显式起身请求在省略或填写任意布尔 `ignore_protection` 时均开启豁免、参数组合校验、请求不会继承豁免、原有过流锁定解除、恢复结束后重新检测电流和倒地、超时锁定保留，以及关节目标检查不受影响。

### 语音／视觉开关验证记录

- 网页回归 12 项通过，包括明确发送开启／关闭值、预留视觉不可开启、语音错误状态和断线后的迟到回复。
- Linux 下语音输入与适配测试 29 项通过；机器人语音后台 5 项专项测试通过，涵盖进程启停、录音子进程退出、不使能电机、旧请求失效等。
- 整个 Rust 工作区 `cargo check --workspace --offline --locked` 通过。工作区协议／BLE／媒体测试通过；robotd 完整测试仍有下节列出的 5 项原有失败。
- robotd 和 mediad 的 aarch64 程序已编译，保存在仓库 `tmp/feature-switch-release/`，SHA-256 记录在同目录 `manifest.json`。构建基于用户提交的 master `0edf110`，包含空闲手柄不取消语音的修正；该修正的专项测试通过。该目录中的 robotd 随下述嘴部 ID 修复同步更新。
- 最初因旧 IP `172.20.10.5` 无法访问而未部署；2026-10-31 18:32 已连接新 IP `192.168.3.127`，核对板上 robotd／mediad 哈希与上述语音开关构建一致，确认程序已安装。真实麦克风与口令动作仍未验证。

### 语音启动超时修复记录（2026-10-31）

- `192.168.3.130` 的模型初始化实测约 33.4 秒，超过旧适配器的 20 秒限制。首次音频等待现为 90 秒，录音就绪后的 0.8 秒心跳期限不变；适配器异常原因会传回网页。
- Python 语音测试 32 项、robotd 语音测试 6 项通过，覆盖慢加载、启动超时、就绪后音频中断、具体错误返回，以及原有启停和输入门控。
- 独立适配器在实机约 33.7 秒收到真实麦克风心跳，连续 5 秒保持就绪，退出后无遗留 `arecord`；上下文始终禁止运动，没有连接机器人运动接口。口令识别准确率和实际口令动作尚未验证。
- 20:40 已安装新 robotd，SHA-256 为 `cca6bdda50b3a4f865e6dcae5a3d5af424ae0303cad0c3ef9488cad5ddea0dc6`；备份位于当前 release 的 `bin/robotd.speech-startup-backup-20261031-204042`。此次只替换 robotd，保留之前同步读修复。
- 重启后 `robot.speech` 为关闭，`torque_off=true`，控制循环约 50 Hz。诊断期间曾读到 CPU 约 110°C、频率 408 MHz；重启后复查约 86°C，仍需检查散热。随后 SSH、8080 和 8443 均超时，网页实际开关流程暂未验证完成。
- 构建、安装及验证记录在 `tmp/speech-startup-fix/`；板上安装包在 `/home/radxa/speech-startup-fix-20261031`。

### 舵机 ID 修复记录（2026-10-31）

- 修正嘴部总线 ID 为 34，同步诊断示例和本地硬件说明；61 维观测／14 维动作及嘴部索引保持原值。
- 修复键盘客户端对 journald 字节数组日志的解码和故障识别。
- 控制库测试 93 项、Linux 键盘测试 5 项通过；控制库示例编译检查、aarch64 robotd 构建通过。
- 新 robotd SHA-256：`cc5ee9037af27b45f16cdbb467205c2e0efc6cb83036335cf4aede9feaffed1e`。
- 部署包：仓库 `tmp/bus-id-repair.tar.gz`，内有程序、键盘脚本、校验文件和 `install.sh`。安装会备份旧文件，停止 servo-web，启动 robotd／mediad，不发送运动指令。
- 经用户确认，已于 2026-10-31 18:37（北京时间）部署到 `192.168.3.127`，核对板上文件 SHA-256 与本地构建一致。robotd／mediad 为 active，servo-web 为 inactive；本次没有更改服务的开机启用配置。
- 真机验证：`healthy=true`，`startup_failures=0`，`consecutive_errors=0`，控制循环约 `50.04 Hz`，IMU `ready=true`，`torque_off=true`；StandUp 模型为 `standup_hd1910_v6.onnx`。
- 独立 Edge 经网页通道验证 `connected / control open` 和上述健康信息；语音查询为 `available=true, enabled=false, state=off`，视觉为预留状态。验证结果与截图保存在 `tmp/bus-id-repair/`。
- 验证时机器人处于倒地保护锁定、卸力状态；这与先前总线初始化失败不同。没有自动发送 StandUp 或移动请求，实际起身需在现场扶稳后通过网页按钮验证。
- 回退备份分别位于当前 release 的 `bin/robotd.bus-id-backup-20261031-183755` 与 `scripts/keyboard-control.py.bus-id-backup-20261031-183755`。旧 robotd 仍使用错误的嘴部 ID 15，回退会恢复该故障。

### StandUp 验证与部署记录（语音开关改动之前）

- 浏览器回归：8 项通过。
- duck-control：93 项通过；duck-ipc-proto：51 项通过；mediad：42 项通过；padd：6 项通过。
- robotd：101 项通过、5 项失败。将修改前的 `d1e9e7d` 放入独立工作区复测，得到 96 项通过、同样 5 项失败，确认这 5 项不是本次修改引入：
  - `a_restart_asks_for_no_torque`
  - `robot_init_powers_the_joints_and_ramps_home`
  - `robot_relax_cuts_power_and_returns_to_limp`
  - `the_loop_holds_the_pose_it_started_in`
  - `the_loop_waits_for_the_bus_rather_than_giving_up`
- 两个 aarch64 发布程序编译成功；本次变更涉及的 Rust 代码通过格式检查。
- 在线部署前读取到 robotd 健康、IMU 就绪、`robot.safeToRestart.safe=true`，StandUp 文件为 `standup_hd1910_v6.onnx`。
- 网络恢复后，已于 2026-10-31 14:53（北京时间）部署 robotd 和 mediad，重启并确认两个服务正常，恢复了原本运行的 padd / platform-control。
- 独立 Edge 验证 `connected` / `control open`、健康正常、IMU 就绪；发送 `on=false, stand_up=false, ignore_protection=true` 得到预期的 `ignore_protection requires stand_up=true` 拒绝，确认新版参数经过网页通道到达 robotd。该验证没有触发舵机动作，实际起身仍需在现场点击按钮验证。
- 页面仍可能提示 API v18 / v17 不同：`hello` 由此次未更新的 updaterd 回答，不能据此判断 robotd 是旧版；以上实际参数校验已经确认 robotd 支持本次新增字段。

部署目录：`/opt/robot/daemon/releases/0.10.0-dev.local.1791447162.g04b1c00/bin/`。
目录名是既有安装目录，不能用它判断此次二进制是否更新；本次文件 SHA-256：

| 程序 | SHA-256 |
|---|---|
| robotd | `f89a7ac2692fd9c1942fa1254982c283719bf12735c59f0eaa0e7f07f5d26c45` |
| mediad | `2ad895b90818001f62f6bf2b040dd9e0efe48eeb9e43a8feefeee7ffb5b8ba22` |

同目录下保留了本次更新前的备份：

```text
robotd.web-standup-override-backup-20261031-145339
mediad.web-standup-override-backup-20261031-145339
```

需要回退时，在机器人停止动作后同时恢复这两个备份并重启对应服务，随后 Ctrl+F5 刷新网页。
