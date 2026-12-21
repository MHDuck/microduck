# MicroDuck · RK3566 小智纯文本对话接入与部署

基线为 [Gitee master 2fde228](https://gitee.com/offerexe/microduck_rust/commit/2fde22884c89e45fb041a3b200f3d7f50f2ebb4f)，开发分支 `feature/xiaozhi-text`。接口见 [App JSON-RPC 与 WebSocket 指令](../robot/app-xiaozhi-websocket.md)，新设备流程见 [小智设备首次绑定](../robot/xiaozhi-binding.md)。

**先验证云端是否接收业务文本。** [小智官方协议](https://github.com/78/xiaozhi-esp32/blob/main/docs/websocket.md) 将 `listen/detect` 定义为唤醒词事件。[客户端问题记录](https://github.com/huangjunsen0406/py-xiaozhi/issues/264) 有云端拒绝长文本的实例。已实现该通道、拒绝上报和自建 WSS 切换。只有本人设备完成短句和长句实测，才能判断所用云服务是否满足需求。现有账号、额度和商用授权由服务方决定。不要截断问题或拆成多次唤醒来规避限制。

## 1. 现有控制如何工作

- 板端开机由 systemd 启动 `robotd.service`。它直接执行 `/opt/robot/daemon/current/bin/robotd --socket /run/robotd.sock`，提供控制循环和本机 RPC。程序启动与舵机使能分开。可用 `systemctl cat robotd mediad configd` 核实板上实际启动参数和覆盖配置。
- `mediad.service` 是 App 网关。默认 8080 提供网页和 HTTP 功能，8443 用于 WebRTC 协商。App 的 `DuckRTC.rpc()` 把 JSON-RPC 发送到 WebRTC 的 `control` 数据通道，mediad 按类型分发。8081 是可选的原扩展服务。原 App 的「初始化」发 `system.restartRobot`，configd 通过 systemd 重启 robotd。「起身」经 `robot.enable` 进入控制流程。两者都不用于启动对话。
- 新增独立的 `voiced.service`，开机进入 disabled。关闭开关时只保留轻量接收服务，云连接、激活检查、解码器和播放器按需创建。整机重启后开关默认关闭，身份保留。只开关小智无需 root、重启网关或重启控制服务。

```text
手机键盘 / 手机 Vosk 听写 → 编辑确认 → voice.chat
  ├─ ws://板端:8082/api/voice ───────────────────────────┐
  └─ 原 WebRTC control → mediad → /run/voiced/voice.sock ┤
                                                       ↓
          voiced → HTTPS 检查绑定 → 小智 WSS v1 → 字幕与 Opus
             ↑        状态快照         ↓
             └────────────────  libopus → aplay → 扬声器

原摇杆、运动和板载关键词开关 → 原控制链 → robotd
```

## 2. 改动清单

| 位置 | 改动 |
| --- | --- |
| `duck-ipc-proto/src/lib.rs` | API 23 → 24，增加唯一方法 voice.chat、7 个受限操作、Service::Voice、Prompt 路由及 Unix socket。旧方法不变。 |
| `mediad/src/{route,upstream,session}.rs` | 允许 control 通道访问独立服务，增加只到 voiced 的转发测试。 |
| `btd/src/route.rs`、`updater/src/ipc.rs` | 明确拒绝 BLE 和误投给升级服务的对话请求。 |
| `voiced/src/main.rs`、`service.rs` | 只对话的 WebSocket 和本地 Unix 入口共用同一处理器，检查密钥、忙状态、重复提交、取消和超时。 |
| `voiced/src/cloud.rs`、`audio.rs` | 按 [Linux 客户端](https://github.com/haoyn231/xiaozhi_linux_rs/tree/57981916aafc91b66bba3fc658f7a6be0789c3b6) 的身份与握手实现精简 Rust 客户端。没有链接或启动原录音客户端。 |
| `Cargo.toml`、`Cargo.lock`、`build.sh`、`voiced/systemd`、`voiced/*.sh` | 新 crate、依赖、构建、安装和独立打包。原 xh_push.sh 和 OTA 流程不会自动安装新服务。 |
| `APP/android` | 0.1.29，卡片、通道选择、密钥、开关、输入框、手机听写草稿、设备码、状态、字幕、重新检查、打断。原 DuckRTC 增加白名单。 |
| `voiced/voice_cli.py`、`voiced/tests/e2e.py`、App 测试 | 交互测试工具、模拟小智端到端测试及手机回归。 |

上行 WSS 设置 Device-Id、Client-Id、Protocol-Version 1 和可用的 Bearer 令牌，发送 hello，要求服务端返回 WebSocket 会话 ID。输入只发携带当前 session_id 的 `listen/detect/text`。不发 listen/start 和二进制音频，不申请 MCP，不执行云端设备指令。握手采用 Opus 单声道、24 kHz、20 ms。下行按 v1 裸 Opus 解码，解码器直接输出 24 kHz，复制到双声道 S16_LE。通过管道送到每轮独立的 aplay。没有录音器、ASR、板端 LLM、eSpeak 或口型动作。

服务接受单轮并发，90 秒上限。会话空闲断开后转 standby，下次主动提交再建连。已发出但结果未知的请求不重播。打断、关闭或重启会丢弃旧连接并终止该轮播放器，取消后重新检查绑定。云端能否保留上下文由服务决定。聊天与运动无调用关系，但与原音效共用物理声卡。独占设备冲突时返回播放失败，绝不抢占原服务。

## 3. 直接安装 ARM64 包

以下为已经运行 MicroDuck 的 ARM64 Linux 板，使用原有 mediad 用户组、systemd 和 ALSA。先检查声卡、系统时间和网络。仅在已确认音频硬件正常的板卡低音量测试。已有异常发热、焦味的板卡不要上电复测。

在电脑上将交付的 `microduck-xiaozhi-arm64.tar.gz` 复制到板端。

```bash
scp microduck-xiaozhi-arm64.tar.gz radxa@192.168.1.50:~/
ssh radxa@192.168.1.50
uname -m
systemctl is-active robotd mediad configd
sudo apt-get update
sudo apt-get install -y ca-certificates alsa-utils libopus0 python3
aplay -l
cat /proc/asound/cards
timedatectl status
tar -xzf ~/microduck-xiaozhi-arm64.tar.gz
cd ~/microduck-xiaozhi
sha256sum -c SHA256SUMS
ldd bin/voiced
```

**首装二选一**。停止原来前台运行的 `xiaozhi_linux_rs-aarch64-gnu`，避免同一身份双连接、占用声卡或继续录音。已绑定板使用自己的文件，先备份。若之前绑定的是另一块板，应按新板操作。

```bash
# 已绑定的同一块板，只在首次安装时导入
cp -p ~/xiaozhi/xiaozhi_config.json ~/xiaozhi/xiaozhi_config.before-voiced.json
sudo sh voiced/install.sh bin/voiced "$HOME/xiaozhi/xiaozhi_config.json"

# 新设备首次安装或保留配置升级时，执行这一条即可
sudo sh voiced/install.sh bin/voiced
```

安装器创建独立账户、安装到 `/opt/robot/voice/bin/voiced`，配置保存为 `/etc/robot/voiced.json`，仅 root 和 voiced 组可读。新板使用第一块物理网络接口的 MAC 和新 UUID。导入只读取旧身份和云地址、令牌，旧配置、采集参数或自定义工具不会被复制。已有新配置时不会覆盖身份。默认地址与上游 config.toml 一致，test-token 只是该项目的默认兼容值，实际授权以 OTA 返回及服务商配置为准。

```bash
sudo systemctl status voiced --no-pager
sudo journalctl -u voiced -n 40 --no-pager
sudo ss -ltnp | grep ':8082'
sudo ls -l /run/voiced/voice.sock
# 只在本机查看对话密钥，不要将输出放进工单
sudo python3 -c 'import json; print(json.load(open("/etc/robot/voiced.json"))["access_key"])'
```

**音频**　默认 aplay 使用 `default`，服务 HOME 为 `/var/lib/voiced`。原先 radxa 用户的 `~/.asoundrc` 不会自动生效。若该文件是此板已经验证过的 I2S3 softvol 配置，可单独复制，检查混音器实际音量。不要复制来源不明的 ALSA 配置。

```bash
sudo install -o root -g voiced -m 0640 "$HOME/.asoundrc" /var/lib/voiced/.asoundrc
sudo -u voiced env HOME=/var/lib/voiced aplay -L
amixer -c 0 sget PCM
```

服务默认仅放行 `/dev/snd/controlC0` 和 `/dev/snd/pcmC0D0p` 两个音频节点。若声卡编号不同，用 `sudo systemctl edit voiced` 覆盖 DeviceAllow，先加空的 `DeviceAllow=` 重置列表，再加入与实际声卡一致的 control 与播放 p 节点，同时核对配置内 playback_device。不要开放以 c 结尾的采集节点。调整后执行 `sudo systemctl restart voiced`。默认只限制本服务，原机器人自带的关键词控制和触摸监听各自独立，纯文本部署应让 App 的「板载语音控制」保持关闭，保持 `[audio].pet_detect` 关闭。通过 `sudo fuser -v /dev/snd/pcm*C*c` 检查整板是否还有其他采集进程。

**手机**　安装随附的 MicroDuck-0.1.29.apk。此包使用独立开发签名，与旧版签名不同时不能覆盖安装。保留旧 App 数据时请使用原签名环境构建，或另用测试手机。连上鸭子的 Wi-Fi 或同一可信局域网，进入「功能 → 小智对话」，选择 WebSocket，输入密钥，查询后开启。首次出现设备码时按[绑定方案](../robot/xiaozhi-binding.md)操作。

### 可选 · 接入原 control 通道

只用直连时可以保留原网关。若需原控制通道，同一发行基线下在板端更新 mediad 并重启它。先停止运动、支撑好机器人并断开 App，该步骤会短暂中断相机和控制连接。以下与仓库个人部署流程使用同一安装位置，不改 robotd 文件或策略。若板上采用只读或受管 OTA 发行版，应通过该发行版的构建与升级流程发布 mediad，避免手工改写。

```bash
cd ~/microduck-xiaozhi
ldd bin/mediad
release=$(readlink -e /opt/robot/daemon/current)
test -n "$release" && test -x "$release/bin/mediad" || exit 1
sudo cp -pn "$release/bin/mediad" "$release/bin/mediad.before-voice"
sudo install -m 0755 bin/mediad "$release/bin/mediad.voice-new"
sudo mv "$release/bin/mediad.voice-new" "$release/bin/mediad"
sudo systemctl restart mediad
systemctl is-active mediad voiced robotd
```

重连 App 选择「现有控制通道」。此入口与直连共用密钥，操作不会发往 robotd。若要回退网关，在同一 release 下用备份替换 mediad 后重启 mediad。单独停用语音服务可执行 `sudo systemctl disable --now voiced`，保留身份。恢复执行 `sudo systemctl enable --now voiced`。

## 4. 在测试电脑跑完七个操作

用 Python 3.11 及以上，在工程根目录或解压目录运行。无需 websocat。密钥可在每次执行时隐藏输入，也可仅在当前可信终端设置临时环境变量。请将示例 IP 改为板端地址。

```bash
python3 -m venv .venv-voice
. .venv-voice/bin/activate
python -m pip install 'websockets>=14,<17'
read -rs -p '本机对话密钥 > ' DUCK_VOICE_KEY
export DUCK_VOICE_KEY
host=192.168.1.50
python voiced/voice_cli.py "$host" status
python voiced/voice_cli.py "$host" enable --wait
# 若返回 needs_binding，网页完成绑定后再执行
python voiced/voice_cli.py "$host" restart --wait
python voiced/voice_cli.py "$host" status
python voiced/voice_cli.py "$host" submit '你是谁？' --turn-id demo-01 --wait
python voiced/voice_cli.py "$host" turn --turn-id demo-01
python voiced/voice_cli.py "$host" submit '请用一句话介绍你的名字和你最喜欢的事情。' --turn-id demo-02 --wait
```

短句和长句都应得到对应回答，核对回复内容、最后一个字、实际声音与 completed。若只播放唤醒语、云拒绝长文本、没有音频或回复与问题无关，均视为文本能力未通过。出现 error 后先确认原因，再 restart。以下打断测试在 ready 或 standby 下执行。

```bash
python voiced/voice_cli.py "$host" submit '讲个故事' --turn-id demo-03
python voiced/voice_cli.py "$host" cancel --turn-id demo-03 --wait
python voiced/voice_cli.py "$host" turn --turn-id demo-03
python voiced/voice_cli.py "$host" submit '讲个笑话' --turn-id demo-04
python voiced/voice_cli.py "$host" disable
python voiced/voice_cli.py "$host" status
python voiced/voice_cli.py "$host" submit '你好' --turn-id demo-05
unset DUCK_VOICE_KEY
```

末条应被拒绝 DISABLED。重复测试使用新的 turn_id。原始 WebSocket JSON 和参数错误见[接口文件](../robot/app-xiaozhi-websocket.md)。在另一终端观察 `systemctl show robotd -p MainPID -p NRestarts`、`systemctl status voiced` 和 `sudo fuser -v /dev/snd/*`。正常情况下开关和打断不重启控制器，关闭后没有本服务遗留的播放器。核查运动隔离时可读原 `robot.health`，无需执行动作。

## 5. 云端不支持普通文本时

[自建小智服务端的 listen 处理](https://github.com/xinnan-tech/xiaozhi-esp32-server/blob/main/main/xiaozhi-server/core/handle/textHandler/listenMessageHandler.py) 有普通文字进入对话的分支。先在自己的受控环境验证该版本、授权、唤醒词、LLM 和 TTS。将板端 voiced.json 中以下三个字段合并到现有配置，保留本机密钥和身份。必须使用受信任证书，只有本机回环测试允许明文上游。不要把真实令牌提交到仓库。

```json
{"ota_url":null,"ws_url":"wss://voice.example.com/xiaozhi/v1/","ws_token":"REPLACE_WITH_DEVICE_TOKEN"}
```

执行 `sudo systemctl restart voiced`，App 重新查询并开启。此模式不使用官方激活码，直接以自建 WSS 认证。需要使用自建绑定流程时应另配兼容的 HTTPS OTA 地址。没有将长文本退化为录音、TTS 回灌或拆分唤醒的逻辑。

## 6. 源码构建与自动测试

在配置好本仓库 Rust、cargo-zigbuild 与 Zig 的 Ubuntu/WSL 中，从新分支根目录运行。新依赖首次构建需要联网。预编译包部署无需执行这些命令。

```bash
bash build.sh -p voiced -p mediad
sh voiced/package.sh
# 得到 target/microduck-xiaozhi-arm64.tar.gz
cargo fmt -p voiced --check
cargo test --locked -p duck-ipc-proto -p btd -p updater --lib
cargo test --locked -p voiced
cargo build --locked -p voiced
# 当前环境需 libopus0、Python 3.11+ 与 websockets 14 至 16
python voiced/tests/e2e.py target/debug/voiced
node --test "APP/android/app/src/main/assets/tests/*.test.cjs"
python3 -m unittest discover -s APP/board
# 本机装好 GStreamer WebRTC 开发库后可直接运行完整 mediad 库测试
cargo test --locked -p mediad --lib
```

Windows 按仓库 APP/README.md 配置 JDK 21、Android API 36 和 Build Tools 36。使用原开发签名环境时运行以下命令。

```powershell
.\APP\android\build-apk.ps1
python -m unittest discover -s APP/tests
python APP/tests/verify-apk.py APP/dist/MicroDuck-0.1.29.apk
```

## 7. 本次验证边界

- 两个 ARM64 ELF 已交叉编译，已核对 aarch64。Android 测试包已编译、签名并核对模型与资源。没有安装到真实手机或机器人。
- 本机 Rust 协议、蓝牙和更新服务 282 项、voiced 4 项通过。WSL 缺少宿主 GStreamer 开发库，另用独立测试工程加载原 mediad 路由、会话与上游模块，27 项通过，含 voice.chat 只进入 voiced 的回归。没有跑完整硬件视频管线。
- 本地 `e2e.py` 使用模拟 OTA 和小智 WSS 的回环 ws 替身，实际运行 Linux voiced、WebSocket、Unix socket 和 libopus，将 20 ms 静音帧解码成 1920 字节双声道 PCM，由测试播放器校验参数、排空、退出与打断。覆盖错误密钥、未知请求、音频拒绝、忙、重复轮、断网、设备码、云拒绝、无音频与播放失败。未对官方账号发起绑定。
- App 前端 155 项、Python 板端 68 项、Android 相关 7 项通过。无头浏览器回归在并行运行时曾有一次重连后的初始化断言失败，独立复测通过。实机长短句、扬声器、网络重连、账号额度及多客户端使用仍需验收。
