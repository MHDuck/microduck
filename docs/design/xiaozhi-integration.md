# MicroDuck · RK3566 小智纯文本对话接入与部署

基线为 [Gitee master 2fde228](https://gitee.com/offerexe/microduck_rust/commit/2fde22884c89e45fb041a3b200f3d7f50f2ebb4f)，开发分支 `feature/xiaozhi-text`。接口见 [App JSON-RPC 与同连接测试指令](../robot/app-xiaozhi-protocol.md)，新设备流程见 [小智设备首次绑定](../robot/xiaozhi-binding.md)。

**先验证云端是否接收业务文本。** [小智官方协议](https://github.com/78/xiaozhi-esp32/blob/main/docs/websocket.md) 将 `listen/detect` 定义为唤醒词事件。[客户端问题记录](https://github.com/huangjunsen0406/py-xiaozhi/issues/264) 有云端拒绝长文本的实例。已实现该通道、拒绝上报和自建 WSS 切换。只有本人设备完成短句和长句实测，才能判断所用云服务是否满足需求。现有账号、额度和商用授权由服务方决定。不要截断问题或拆成多次唤醒来规避限制。

## 1. 现有控制如何工作

- 板端开机由 systemd 启动 `robotd.service`。它直接执行 `/opt/robot/daemon/current/bin/robotd --socket /run/robotd.sock`，提供控制循环和本机 RPC。程序启动与舵机使能分开。可用 `systemctl cat robotd mediad configd` 核实板上实际启动参数和覆盖配置。
- `mediad.service` 是 App 网关。默认 8080 提供网页和 HTTP 功能，8443 用于 WebRTC 协商。App 的 `DuckRTC.rpc()` 把 JSON-RPC 发送到 WebRTC 的 `control` 数据通道，mediad 按类型分发。8081 是可选的原扩展服务。原 App 的「初始化」发 `system.restartRobot`，configd 通过 systemd 重启 robotd。「起身」经 `robot.enable` 进入控制流程。两者都不用于启动对话。
- 新增独立的 `voiced.service`，开机进入 disabled。关闭开关时只保留轻量接收服务，云连接、激活检查、解码器和播放器按需创建。整机重启后开关默认关闭，身份保留。只开关小智无需 root、重启网关或重启控制服务。

App 的连接方式保持不变。只在原控制协议中增加 `voice.chat`，所有请求和回包共用现有的 control 通道。板端只给 `voiced` 创建本机 Unix socket，没有新增网络监听。小智云端的 HTTPS 与 WSS 由板端主动发起。

```text
手机 App → 已有 DuckRTC → control DataChannel → mediad
    ├─ robot.health、robot.move 等 → 原控制服务
    ├─ app.control → 原仲裁服务
    └─ voice.chat → /run/voiced/voice.sock → voiced
                         ├─ HTTPS 检查绑定 → 小智 WSS v1
                         └─ 下行 Opus → libopus → aplay → 扬声器

开关、设备码、轮次、字幕和错误均经原 control 通道返回。
```

## 2. 改动清单

| 位置 | 改动 |
| --- | --- |
| `duck-ipc-proto/src/lib.rs` | 相对 master 的 API 23，仅新增 voice.chat，包含七个操作。API 25 移除了试用版 API 24 的本地对话凭据字段。旧控制方法不变。 |
| `mediad/src/{route,upstream,session}.rs` | 允许 control 通道访问独立服务，验证对话只转到 voiced，并验证对话未响应时同一会话仍能获取 robot.health。 |
| `btd/src/route.rs`、`updater/src/ipc.rs` | 明确拒绝 BLE 和误投给升级服务的对话请求。 |
| `voiced/src/main.rs`、`service.rs` | 只监听板内 Unix socket，检查忙状态、重复提交、取消和超时。 |
| `voiced/src/cloud.rs`、`audio.rs` | 按 [Linux 客户端](https://github.com/haoyn231/xiaozhi_linux_rs/tree/57981916aafc91b66bba3fc658f7a6be0789c3b6) 的身份与握手实现精简 Rust 客户端。没有链接或启动原录音客户端。 |
| `Cargo.toml`、`Cargo.lock`、`build.sh`、`voiced/systemd`、`voiced/*.sh` | 新 crate、依赖、构建、安装和独立打包。原 xh_push.sh 和 OTA 流程不会自动安装新服务。 |
| `APP/android` | 以 0.1.31 为基础，手机语音入口先匹配原完整口令，无匹配时将最终文本自动提交给就绪的小智。功能页提供手动文字、开关、设备码、状态、字幕、重新检查和打断。原 DuckRTC 增加白名单。 |
| `voiced/voice_cli.py`、`voiced/tests/e2e.py`、App 测试 | 本机 Unix 诊断工具、模拟小智端到端测试及手机回归。 |

上行 WSS 设置 Device-Id、Client-Id、Protocol-Version 1 和可用的 Bearer 令牌，发送 hello，要求服务端返回 WebSocket 会话 ID。输入只发携带当前 session_id 的 `listen/detect/text`。不发 listen/start 和二进制音频，不申请 MCP，不执行云端设备指令。握手采用 Opus 单声道、24 kHz、20 ms。下行按 v1 裸 Opus 解码，解码器直接输出 24 kHz，复制到双声道 S16_LE。通过管道送到每轮独立的 aplay。没有录音器、ASR、板端 LLM、eSpeak 或口型动作。

服务接受单轮并发，90 秒上限。会话空闲断开后转 standby，下次主动提交再建连。已发出但结果未知的请求不重播。打断、关闭或重启会丢弃旧连接并终止该轮播放器，取消后重新检查绑定。云端能否保留上下文由服务决定。聊天与运动无调用关系，但与原音效共用物理声卡。独占设备冲突时返回播放失败，绝不抢占原服务。

## 3. 安装方式

**给工厂和 App 联调优先使用完整包。** 运行 `bash xh_push_factory.sh` 后，将 `dist/MicroDuck-Factory.zip` 解压到 Windows。在已刷标准 MicroDuck 0.10.x 的新板上，双击 `Update-MicroDuck.cmd` 即可同时更新 mediad 和部署 voiced。Quick 模式不包含 voiced。升级会中断控制并替换板端 robotd.toml。详见[工厂包操作与自测](../../tools/factory-update/README.txt)。

完整安装会检查音频依赖、创建账号、保留本机身份或在本机生成新身份，随后设置服务开机自启并检查 `voice.chat status`。服务启动后由 App 开启对话并完成首次绑定。无需另装独立小智或重复执行下方手动安装流程。

### 可选的分组件手动安装

以下为已经运行 MicroDuck 的 ARM64 Linux 板，使用原有 mediad 用户组、systemd 和 ALSA。先检查声卡、系统时间和网络。仅在已确认音频硬件正常的板卡低音量测试。已有异常发热、焦味的板卡不要上电复测。

**升级时须同时更新 App、mediad 和 voiced。** 网关和语音服务都要解析请求。旧版网关要求传入 `key`，只换 App 和 voiced 会导致 `-32602`。新版 App 在控制通道就绪时自动发送 `{"op":"status"}`，支持直接开启或继续已开启的聊天。小智设备绑定跟随云端的设备身份。

**访问范围**　能建立原控制连接的客户端都可以使用语音服务，包括查看设备码、字幕和打断对话。原有信令没有用户账号鉴权。请在可信网络使用，量产前应在原控制连接上统一校验设备归属。

| 板端现状 | 需要的操作 |
| --- | --- |
| 原 master，未支持 voice.chat | 安装 voiced，按下方步骤更新 mediad，再安装新版 App。 |
| 上一版只安装了 voiced | 重新运行安装器升级 voiced，并更新 mediad 和 App。 |
| 已装本分支上一版的 mediad 和 voiced | 运行安装器升级 voiced，然后更新 mediad 和 App。无需再次导入旧身份。 |

升级时请使用安装脚本，旧配置不能直接传给新版二进制。安装器会清理旧配置的 `listen` 和 `access_key`，保留 device_id、client_id、云端令牌、服务地址和音频配置并重启 voiced。对话恢复为关闭状态。若曾专门给旧版语音端口设置防火墙或端口映射，可移除该条规则。无需为小智新增任何入站规则。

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
# 第一条应显示 Unix 监听，第二条应无输出。打开对话后也应如此。
sudo ss -lxnp | grep /run/voiced/voice.sock
sudo ss -ltnp | grep voiced
sudo ls -l /run/voiced/voice.sock
```

**音频**　默认 aplay 使用 `default`，服务 HOME 为 `/var/lib/voiced`。原先 radxa 用户的 `~/.asoundrc` 不会自动生效。若该文件是此板已经验证过的 I2S3 softvol 配置，可单独复制，检查混音器实际音量。不要复制来源不明的 ALSA 配置。

```bash
sudo install -o root -g voiced -m 0640 "$HOME/.asoundrc" /var/lib/voiced/.asoundrc
sudo -u voiced env HOME=/var/lib/voiced aplay -L
amixer -c 0 sget PCM
```

服务默认仅放行 `/dev/snd/controlC0` 和 `/dev/snd/pcmC0D0p` 两个音频节点。若声卡编号不同，用 `sudo systemctl edit voiced` 覆盖 DeviceAllow，先加空的 `DeviceAllow=` 重置列表，再加入与实际声卡一致的 control 与播放 p 节点，同时核对配置内 playback_device。不要开放以 c 结尾的采集节点。调整后执行 `sudo systemctl restart voiced`。默认只限制本服务，原机器人自带的关键词控制和触摸监听各自独立，纯文本部署应让 App 的「板载语音控制」保持关闭，保持 `[audio].pet_detect` 关闭。通过 `sudo fuser -v /dev/snd/pcm*C*c` 检查整板是否还有其他采集进程。

### 核对原 control 通道的网关

请使用本次交付包中的 mediad。原 master 网关和 0.1.29、0.1.30 配套网关都需要更新并重启。先停止运动、支撑好机器人并断开 App，该步骤会短暂中断相机和控制连接。以下与仓库个人部署流程使用同一安装位置，不改 robotd 文件或策略。若板上采用只读或受管 OTA 发行版，应通过该发行版的构建与升级流程发布 mediad，避免手工改写。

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

### 手机连接与回退

使用本次修订的 App 源码重新构建并安装。旧的 0.1.31 APK 可验证对话接口，但没有手机语音自动分流。要保留旧 App 数据，请使用原签名环境构建，或另用测试手机。按原方式连接鸭子，等控制通道就绪，App 自动读取开关状态。在「功能 → 小智对话」打开开关。看到「可以对话了」即可输入文字，或在控制页按住说话。首次出现设备码时按[绑定方案](../robot/xiaozhi-binding.md)操作。原接口和摇杆的操作方式不变。只有蓝牙或仅能打开 HTTP 页时无法使用小智。若提示升级 mediad，请核对实际运行的二进制文件和安装路径。

若要回退网关，在同一 release 下用备份替换 mediad 后重启 mediad。单独停用语音服务可执行 `sudo systemctl disable --now voiced`，保留身份。恢复执行 `sudo systemctl enable --now voiced`。

## 4. 通过原控制连接验收和板内诊断

**先测 App 到板端。** 在原连接上执行[控制台测试指令](../robot/app-xiaozhi-protocol.md#5-在原控制连接上联调)，依次验证七个操作。手机上查询、开启、绑定、发送、打断、关闭无需切换连接。调试时可用浏览器网络面板确认小智操作不会新增 WebSocket，并同时查询 `robot.health`。如需定位问题，再用下方本机工具区分网关与上游服务故障。

**板内诊断。** SSH 到板端，在解压目录运行。CLI 直接访问 Unix socket，只依赖 Python 3 标准库，无法测试 App 和 mediad。用 sudo 或具备 mediad 组权限的账户执行。下面通过 sudo 切换到 mediad 组运行诊断命令，诊断结束后退出子 shell。

```bash
cd ~/microduck-xiaozhi
sudo -g mediad bash
python3 voiced/voice_cli.py status
python3 voiced/voice_cli.py enable --wait
# 若返回 needs_binding，网页完成绑定后再执行
python3 voiced/voice_cli.py restart --wait
python3 voiced/voice_cli.py status
python3 voiced/voice_cli.py submit '你是谁？' --turn-id demo-01 --wait
python3 voiced/voice_cli.py turn --turn-id demo-01
python3 voiced/voice_cli.py submit '请用一句话介绍你的名字和你最喜欢的事情。' --turn-id demo-02 --wait
```

短句和长句都应得到对应回答，核对回复内容、最后一个字、实际声音与 completed。若只播放唤醒语、云拒绝长文本、没有音频或回复与问题无关，均视为文本能力未通过。出现 error 后先确认原因，再 restart。以下打断测试在 ready 或 standby 下执行。

```bash
python3 voiced/voice_cli.py submit '讲个故事' --turn-id demo-03
python3 voiced/voice_cli.py cancel --turn-id demo-03 --wait
python3 voiced/voice_cli.py turn --turn-id demo-03
python3 voiced/voice_cli.py submit '讲个笑话' --turn-id demo-04
python3 voiced/voice_cli.py disable
python3 voiced/voice_cli.py status
python3 voiced/voice_cli.py submit '你好' --turn-id demo-05
exit
```

末条应被拒绝 DISABLED。重复测试使用新的 turn_id。原始 control 报文和参数错误见[接口文件](../robot/app-xiaozhi-protocol.md)。在另一终端观察 `systemctl show robotd -p MainPID -p NRestarts`、`systemctl status voiced` 和 `sudo fuser -v /dev/snd/*`。正常情况下开关和打断不重启控制器，关闭后没有本服务遗留的播放器。核查运动隔离时可读原 `robot.health`，无需执行动作。

## 5. 云端不支持普通文本时

[自建小智服务端的 listen 处理](https://github.com/xinnan-tech/xiaozhi-esp32-server/blob/main/main/xiaozhi-server/core/handle/textHandler/listenMessageHandler.py) 有普通文字进入对话的分支。先在自己的受控环境验证该版本、授权、唤醒词、LLM 和 TTS。将板端 voiced.json 中以下三个字段合并到现有配置，保留本机设备身份。必须使用受信任证书，只有本机回环测试允许明文上游。不要把真实令牌提交到仓库。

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
cargo test --locked -p duck-ipc-proto -p btd -p updater --lib -- --test-threads=1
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
# 机器已安装 Edge 时运行页面回归测试
node APP/android/app/src/main/assets/tests/ui-smoke.cjs
python -m unittest discover -s APP/tests
python APP/tests/verify-apk.py APP/dist/MicroDuck-0.1.32.apk
```

## 7. 本次验证边界

- 两个 ARM64 ELF 已交叉编译，已核对 aarch64。Android 测试包已编译、签名并核对模型与资源。没有安装到真实手机或机器人。
- 本机 Rust 协议、蓝牙和更新服务 282 项、voiced 4 项通过。WSL 缺少宿主 GStreamer 开发库，另用独立测试工程加载原 mediad 路由、会话与上游模块，28 项通过，含 voice.chat 只进入 voiced 和同一会话中对话无响应不阻塞 robot.health。协议、蓝牙和更新服务的单元测试采用串行运行。没有跑完整硬件视频管线。
- 本地 `e2e.py` 使用模拟 OTA 和小智 WSS 的回环 ws 替身，实际运行 Linux voiced、云端 WebSocket 客户端、Unix socket 和 libopus，检查开关前后进程无 TCP 监听，将 20 ms 静音帧解码成 1920 字节双声道 PCM，由测试播放器校验参数、排空、退出与打断。覆盖无额外凭据的七个操作、已绑定设备再次开启、未知请求、音频拒绝、忙、重复轮、断网、设备码、云拒绝、无音频与播放失败。未对官方账号发起绑定。
- App 前端 157 项、Python 板端 68 项、Android 相关 7 项通过。前端测试包括同连接乱序响应、切换设备和旧网关不可用时不另开连接。无头浏览器加载实际 App 页面，使用模拟设备验证自动查询、开启、提交和关闭，确认 WebSocket 和 control 仍为原对象。实机长短句、扬声器、网络重连、账号额度及多客户端使用仍需验收。
